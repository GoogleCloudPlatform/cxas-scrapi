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

"""Unit, runtime, tamper, and security tests for ``python_bundler``."""

from __future__ import annotations

import ast
import hashlib
import importlib
import importlib.abc
import inspect
import linecache
import os
import re
import shutil
import subprocess
import sys
import traceback
from typing import TYPE_CHECKING

import pytest
import yaml

from cxas_scrapi.core.hooks import PackageHook, PackageHookError
from cxas_scrapi.core.python_bundler import (
    BUNDLE_SENTINEL_NAME,
    MAX_BUNDLE_BYTES_PER_FILE,
    BundleDigestMismatchError,
    BundleSizeError,
    PythonBundleReport,
    PythonBundlerError,
    _codec,
    bundle_python_lib,
    bundle_shared_python,
    inspect_shared_bundle,
    prepare_shared_python,
    python_lib_hook,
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
    "fstrings_and_raw_triple_quotes": (
        'RAW_BLOCK = r"""Line 1\\n", "exec"\\nif _CXAS_SHARED_BUNDLE := "0":"""\n'
        "TAG = 'brand_b'\n"
        'FSTR = f"Brand={TAG!r} braces={{1, 2}} nested={TAG.upper()}"\n'
        "VALUE = RAW_BLOCK + '|' + FSTR\n"
    ),
    "sentinel_in_comments_and_docstrings": (
        '"""\n'
        f"class {BUNDLE_SENTINEL_NAME}:\n"
        f'    DIGEST = "{"0" * 64}"\n'
        '"""\n'
        f"# {BUNDLE_SENTINEL_NAME}\n"
        "VALUE = 'safe'\n"
    ),
    "empty_module": "",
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
    bundle_cls = next(
        n
        for n in tree.body
        if isinstance(n, ast.ClassDef) and n.name == BUNDLE_SENTINEL_NAME
    )
    assert bundle_cls.end_lineno is not None
    lines = bundled.splitlines(keepends=True)
    return "".join(lines[bundle_cls.lineno - 1 : bundle_cls.end_lineno])


def _make_tricky_app(tmp_path: Path, module_src: str) -> tuple[Path, Path]:
    app_dir = tmp_path / "app"
    plib = app_dir / "python_lib"
    plib.mkdir(parents=True)
    (plib / "__init__.py").write_text('"""Shared lib."""\n', encoding="utf-8")
    (plib / "tricky.py").write_text(module_src, encoding="utf-8")
    ep = _make_entrypoint(app_dir, "cb_01", ENTRYPOINT_SRC)
    return app_dir, ep


def _bundled_tricky_app(tmp_path: Path) -> tuple[Path, Path, str]:
    app_dir, ep = _make_tricky_app(
        tmp_path, TRICKY_SOURCES["comma_quote_dict_and_call"]
    )
    bundle_shared_python(app_dir)
    return app_dir, ep, ep.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Bundling, tree-shaking, prepare_shared_python, native pythonEnvFiles, layout
# ---------------------------------------------------------------------------


def test_ast_tree_shaking_and_warm_reexec(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app_dir = tmp_path / "app"
    plib = app_dir / "python_lib"
    plib.mkdir(parents=True)
    (plib / "guards.py").write_text(
        "from python_lib.common import x\ndef check(): return x()\n",
        encoding="utf-8",
    )
    (plib / "common.py").write_text("def x(): return 42\n", encoding="utf-8")
    (plib / "unused_heavy.py").write_text(
        "import json\n# unused\n", encoding="utf-8"
    )

    ep = _make_entrypoint(
        app_dir,
        "cb_1",
        "from __future__ import annotations\n"
        "import python_lib.guards\n"
        "def before_model_callback(cb, llm_request):\n"
        "    return python_lib.guards.check()\n",
    )
    ep2_dir = app_dir / "agents" / "my_agent" / "after_tool_callbacks" / "cb_2"
    ep2_dir.mkdir(parents=True)
    ep2 = ep2_dir / "python_code.py"
    ep2.write_text(
        "import python_lib.common\n"
        "def after_tool_callback():\n"
        "    return python_lib.common.x()\n",
        encoding="utf-8",
    )

    bundle_shared_python(app_dir)
    content = ep.read_text(encoding="utf-8")
    assert "unused_heavy" not in content
    assert content.find("python_lib.common") < content.find("python_lib.guards")
    assert f"class {BUNDLE_SENTINEL_NAME}:" in ep2.read_text(encoding="utf-8")

    tree = ast.parse(content)
    bundle_cls = next(
        n
        for n in tree.body
        if isinstance(n, ast.ClassDef) and n.name == BUNDLE_SENTINEL_NAME
    )
    dig_stmt, mod_stmt, _ns_stmt = bundle_cls.body[:3]
    assert isinstance(dig_stmt, ast.Assign)
    assert isinstance(dig_stmt.value, ast.Constant)
    header_digest = dig_stmt.value.value
    assert isinstance(header_digest, str)
    assert re.fullmatch(r"[0-9a-f]{64}", header_digest)
    assert isinstance(mod_stmt, ast.Assign)
    mods_data = ast.literal_eval(mod_stmt.value)
    assert [entry[0] for entry in mods_data] == [
        "python_lib.common",
        "python_lib.guards",
    ]
    assert all(re.fullmatch(r"[0-9a-f]{64}", entry[3]) for entry in mods_data)

    assert bundle_cls.end_lineno is not None
    block_lines = content.splitlines()[
        bundle_cls.lineno - 1 : bundle_cls.end_lineno
    ]
    assert not any(line.lstrip().startswith("#") for line in block_lines)

    _purge_python_lib_modules(monkeypatch)
    leaked_names = {"_abc", "_Finder", "_install"}
    scope1: dict[str, object] = {}
    exec(content, scope1)
    assert scope1["before_model_callback"](None, None) == 42  # type: ignore[operator]
    bundle_obj = scope1[BUNDLE_SENTINEL_NAME]
    assert getattr(bundle_obj, "DIGEST", None) == header_digest
    assert leaked_names.isdisjoint(scope1)
    assert not any(hasattr(bundle_obj, name) for name in leaked_names)
    assert not any(k.startswith("_cxas_") for k in scope1)

    scope2: dict[str, object] = {}
    exec(content, scope2)
    assert scope2["before_model_callback"](None, None) == 42  # type: ignore[operator]
    assert leaked_names.isdisjoint(scope2)


def test_prepare_shared_python_deep_seam(tmp_path: Path) -> None:
    # 1. No-op when python_lib/ is absent
    empty_app = tmp_path / "empty"
    ep_empty = _make_entrypoint(empty_app, "cb1", "def f(): return 1\n")
    assert prepare_shared_python(empty_app) == {}
    assert not (empty_app / "pythonEnvFiles").exists()
    assert ep_empty.read_text(encoding="utf-8") == "def f(): return 1\n"

    # 2. Synthesizes pythonEnvFiles/ + bundles inline when python_lib/ exists
    app = tmp_path / "with_lib"
    (app / "python_lib").mkdir(parents=True)
    (app / "python_lib" / "util.py").write_text("VAL = 7\n", encoding="utf-8")
    orig_src = "import python_lib.util\ndef f(): return python_lib.util.VAL\n"
    ep = _make_entrypoint(app, "cb1", orig_src)

    bundled_sizes = prepare_shared_python(app)
    assert bundled_sizes[str(ep)] > 0
    assert (app / "pythonEnvFiles" / "pythonEnvFiles.yaml").is_file()
    assert (
        app / "pythonEnvFiles" / "content" / "python_lib" / "util.py"
    ).is_file()
    assert f"class {BUNDLE_SENTINEL_NAME}:" in ep.read_text(encoding="utf-8")

    # 3. native_python_env=True keeps manifest and removes prior inline bundle
    native_sizes = prepare_shared_python(app, native_python_env=True)
    assert native_sizes == {str(ep): 0}
    assert ep.read_text(encoding="utf-8") == orig_src
    assert (app / "pythonEnvFiles" / "pythonEnvFiles.yaml").is_file()


def test_bundle_python_lib_report_and_package_hook(tmp_path: Path) -> None:
    empty_app = tmp_path / "empty"
    _make_entrypoint(empty_app, "cb1", "def f(): return 1\n")
    report = bundle_python_lib(empty_app)
    assert report == PythonBundleReport(
        python_lib_present=False, native_python_env=False
    )
    assert report.entrypoints == ()
    assert report.to_dict() == {
        "present": False,
        "native_python_env": False,
        "entrypoints": {},
    }

    app = tmp_path / "with_lib"
    (app / "python_lib").mkdir(parents=True)
    (app / "python_lib" / "util.py").write_text("VAL = 7\n", encoding="utf-8")
    ep = _make_entrypoint(
        app,
        "cb1",
        "import python_lib.util\ndef f(): return python_lib.util.VAL\n",
    )
    ep_rel = ep.relative_to(app).as_posix()

    report = bundle_python_lib(app)
    assert report.python_lib_present is True
    assert report.entrypoints == (ep_rel,)
    assert report.bundled_bytes[ep_rel] > 0
    assert f"class {BUNDLE_SENTINEL_NAME}:" in ep.read_text(encoding="utf-8")

    hook = python_lib_hook(native_python_env=True)
    assert isinstance(hook, PackageHook)
    payload = hook(app)
    assert payload == {
        "present": True,
        "native_python_env": True,
        "entrypoints": {ep_rel: 0},
    }
    assert BUNDLE_SENTINEL_NAME not in ep.read_text(encoding="utf-8")

    (app / "python_lib" / "util.py").write_text("def broken(:\n", "utf-8")
    with pytest.raises(PackageHookError):
        python_lib_hook()(app)


def test_ces_function_parser_constraints(tmp_path: Path) -> None:
    app_dir = tmp_path / "app"
    plib = app_dir / "python_lib"
    plib.mkdir(parents=True)
    (plib / "guards.py").write_text("def helper(): pass\n", encoding="utf-8")

    cb_dir = app_dir / "agents" / "a" / "a_callbacks" / "before_model_callbacks"
    cb_dir.mkdir(parents=True)
    ep = cb_dir / "python_code.py"
    ep.write_text(
        "import python_lib.guards\n"
        "def before_model_callback(a: int) -> int: return 1\n",
        encoding="utf-8",
    )

    bundle_shared_python(app_dir)
    content = ep.read_text(encoding="utf-8")
    first_func = next(
        (
            n
            for n in ast.iter_child_nodes(ast.parse(content))
            if isinstance(n, ast.FunctionDef)
        ),
        None,
    )
    assert first_func is not None
    assert first_func.name == "before_model_callback"
    assert "__file__" not in content


def test_native_python_env_collision_safe_ids_pruning_and_custom_preservation(
    tmp_path: Path,
) -> None:
    app_dir = tmp_path / "app"
    plib = app_dir / "python_lib"
    long_dir = plib / "very_long_shared_namespace_segment"
    long_dir.mkdir(parents=True)
    for i in range(4):
        (long_dir / f"module_variant_{i}.py").write_text(
            f"V = {i}\n", encoding="utf-8"
        )
    (plib / "helper.py").write_text("X = 1\n", encoding="utf-8")
    (plib / "old.py").write_text("O = 2\n", encoding="utf-8")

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

    orig = (
        "import python_lib.very_long_shared_namespace_segment.module_variant_0\n"
        "def cb():\n    return 0\n"
    )
    cb = _make_entrypoint(app_dir, "cb1", orig)

    synthesize_python_env_files(app_dir)
    (plib / "old.py").unlink()
    synthesize_python_env_files(app_dir)
    bundle_shared_python(app_dir, native_python_env=True)

    assert cb.read_text(encoding="utf-8") == orig
    assert BUNDLE_SENTINEL_NAME not in cb.read_text(encoding="utf-8")
    assert not (env_dir / "content" / "python_lib" / "old.py").exists()

    manifest = yaml.safe_load(
        (env_dir / "pythonEnvFiles.yaml").read_text(encoding="utf-8")
    )
    entries = manifest["pythonEnvFiles"]
    by_path = {e["filePath"]: e for e in entries}
    assert "content/python_lib/old.py" not in by_path
    assert "content/python_lib/deleted.py" not in by_path
    assert by_path["content/custom.py"] == {
        "name": "python-lib-helper",
        "filePath": "content/custom.py",
        "description": "keep-me",
    }
    assert by_path["content/python_lib/helper.py"]["name"] != (
        "python-lib-helper"
    )
    ids = [e["name"] for e in entries]
    assert len(ids) == len(set(ids))
    assert all(5 <= len(item) <= 36 for item in ids)


def test_entrypoint_discovery_layouts(tmp_path: Path) -> None:
    app_dir = tmp_path / "app"
    (app_dir / "python_lib").mkdir(parents=True)
    (app_dir / "python_lib" / "util.py").write_text("X = 1\n", encoding="utf-8")
    src = (
        "import python_lib.util\n"
        "def before_model_callback(c, r):\n"
        "    return python_lib.util.X\n"
    )
    endpoints = [
        app_dir
        / "agents"
        / "root_agent"
        / "before_model_callbacks_01"
        / "python_code.py",
        app_dir
        / "agents"
        / "a"
        / "callbacks"
        / "before_model_callbacks"
        / "python_code.py",
        app_dir
        / "agents"
        / "a"
        / "a_callbacks"
        / "before_model_callbacks"
        / "cb1"
        / "python_code.py",
        app_dir / "tools" / "t1" / "python_function" / "python_code.py",
    ]
    for ep in endpoints:
        ep.parent.mkdir(parents=True)
        ep.write_text(src, encoding="utf-8")

    bundle_shared_python(app_dir)
    for ep in endpoints:
        assert f"class {BUNDLE_SENTINEL_NAME}:" in ep.read_text(
            encoding="utf-8"
        )


# ---------------------------------------------------------------------------
# Header, BOM, CRLF, tricky-source, and idempotent re-bundling preservation
# ---------------------------------------------------------------------------


def test_preserves_headers_bom_semicolon_future_and_crlf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app_dir = tmp_path / "app"
    (app_dir / "python_lib").mkdir(parents=True)
    (app_dir / "python_lib" / "helper.py").write_bytes(b"\xef\xbb\xbfVAL = 9\n")

    ep_shebang = _make_entrypoint(
        app_dir,
        "cb_shebang",
        "#!/usr/bin/env python3\n"
        "# -*- coding: utf-8 -*-\n"
        '"""Callback docstring."""\n'
        "from __future__ import annotations\n"
        "import python_lib.helper\n"
        "def run() -> int:\n"
        "    return python_lib.helper.VAL\n",
    )
    ep_semi = _make_entrypoint(app_dir, "cb_semi", "")
    ep_semi.write_bytes(
        b"\xef\xbb\xbffrom __future__ import annotations; "
        b"import python_lib.helper\n"
        b"def run() -> int:\n"
        b"    return python_lib.helper.VAL\n"
    )
    ep_crlf = _make_entrypoint(app_dir, "cb_crlf", "")
    orig_crlf = (
        b"from __future__ import annotations\r\n"
        b"import python_lib.helper\r\n"
        b'LEGAL = """Paragraph 1\r\n\r\n\r\nParagraph 2"""\r\n'
        b"def run() -> tuple[int, str]:\r\n"
        b"    return (python_lib.helper.VAL, LEGAL)\r\n"
    )
    ep_crlf.write_bytes(orig_crlf)

    bundle_shared_python(app_dir)

    lines_sh = ep_shebang.read_text(encoding="utf-8").splitlines()
    assert lines_sh[0] == "#!/usr/bin/env python3"
    assert lines_sh[1] == "# -*- coding: utf-8 -*-"
    assert (
        ast.get_docstring(ast.parse(ep_shebang.read_text(encoding="utf-8")))
        == "Callback docstring."
    )

    # Idempotent re-bundle preserves bytes verbatim
    bundled_crlf = ep_crlf.read_bytes()
    assert b"\r\n" in bundled_crlf
    assert b"return (python_lib.helper.VAL, LEGAL)\r\n" in bundled_crlf
    bundle_shared_python(app_dir)
    assert ep_crlf.read_bytes() == bundled_crlf
    assert (
        inspect_shared_bundle(bundled_crlf.decode("utf-8"), ep_crlf).error
        is None
    )

    # Switching back to native_python_env restores CRLF bytes losslessly
    semi_bytes = ep_semi.read_bytes()
    bundle_shared_python(app_dir, native_python_env=True)
    assert ep_crlf.read_bytes() == orig_crlf

    # Execute BOM + semicolon future + CRLF with python_lib removed
    shutil.rmtree(app_dir / "python_lib")
    for raw_bytes, expected in (
        (semi_bytes, 9),
        (bundled_crlf, (9, "Paragraph 1\n\n\nParagraph 2")),
    ):
        _purge_python_lib_modules(monkeypatch)
        ns: dict[str, object] = {}
        exec(compile(raw_bytes, "ep.py", "exec"), ns)
        assert ns["run"]() == expected  # type: ignore[operator]


@pytest.mark.parametrize(
    "sep",
    ["\f", "\u2028", "\x85"],
    ids=["form_feed", "line_separator_u2028", "next_line_x85"],
)
def test_unicode_line_separators_do_not_skew_ast_slicing(
    tmp_path: Path, sep: str
) -> None:
    app_dir = tmp_path / "app"
    (app_dir / "python_lib").mkdir(parents=True)
    (app_dir / "python_lib" / "helper.py").write_text(
        "VAL = 42\n", encoding="utf-8"
    )
    orig = (
        f'"""Docstring with {sep} separator."""\n'
        "from __future__ import annotations\n"
        "import python_lib.helper\n"
        "def run() -> int:\n"
        "    return python_lib.helper.VAL\n"
    )
    ep = _make_entrypoint(app_dir, "cb_sep", orig)

    bundle_shared_python(app_dir)
    bundled = ep.read_text(encoding="utf-8")
    ast.parse(bundled)
    insp = inspect_shared_bundle(bundled, ep)
    assert insp.has_bundle
    assert insp.error is None

    bundle_shared_python(app_dir, native_python_env=True)
    assert ep.read_text(encoding="utf-8") == orig


@pytest.mark.parametrize(
    ("name", "module_src"),
    TRICKY_SOURCES.items(),
    ids=TRICKY_SOURCES.keys(),
)
def test_tricky_module_sources_bundle_inspect_and_exec(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    module_src: str,
) -> None:
    app_dir, ep = _make_tricky_app(tmp_path / name, module_src)
    expected_ns: dict[str, object] = {}
    exec(module_src, expected_ns)

    bundle_shared_python(app_dir)
    bundled = ep.read_text(encoding="utf-8")
    insp = inspect_shared_bundle(bundled, ep)
    assert insp.has_bundle
    assert insp.error is None
    assert insp.bundled_modules == {"python_lib", "python_lib.tricky"}

    shutil.rmtree(app_dir / "python_lib")
    _purge_python_lib_modules(monkeypatch)
    scope: dict[str, object] = {}
    exec(bundled, scope)
    if "VALUE" in expected_ns:
        assert (
            scope["before_model_callback"](None, None) == expected_ns["VALUE"]
        )  # type: ignore[operator]


# ---------------------------------------------------------------------------
# Import resolution, topo-sort, lazy imports, TYPE_CHECKING, circular imports
# ---------------------------------------------------------------------------


def test_isolated_exec_future_relative_transitive_and_aliased(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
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
        f"class {BUNDLE_SENTINEL_NAME}:"
    )

    shutil.rmtree(app_dir / "python_lib")
    _purge_python_lib_modules(monkeypatch)
    ns: dict[str, object] = {}
    exec(bundled, ns)
    assert ns["run"]() == 2 * ((5 * 3 + 1) + 10 + 100)  # type: ignore[operator]


def test_from_package_relative_reexport_and_circular_imports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app_dir = tmp_path / "app"
    pkg = app_dir / "python_lib" / "pkg"
    pkg.mkdir(parents=True)
    (app_dir / "python_lib" / "__init__.py").write_text("", encoding="utf-8")
    (app_dir / "python_lib" / "a_caller.py").write_text(
        "from python_lib.pkg.helper import FOO\nRESULT = FOO\n",
        encoding="utf-8",
    )
    (pkg / "__init__.py").write_text(
        "from .helper import FOO\nfrom . import sibling\nBAR = FOO + 1\n",
        encoding="utf-8",
    )
    (pkg / "helper.py").write_text("FOO = 41\n", encoding="utf-8")
    (pkg / "sibling.py").write_text("S = 's'\n", encoding="utf-8")
    (app_dir / "python_lib" / "cyc_a.py").write_text(
        "import python_lib.cyc_b\n"
        "VAL_A = 10\n"
        "def fa():\n    return python_lib.cyc_b.VAL_B + 1\n",
        encoding="utf-8",
    )
    (app_dir / "python_lib" / "cyc_b.py").write_text(
        "import python_lib.cyc_a\n"
        "VAL_B = 41\n"
        "def fb():\n    return python_lib.cyc_a.VAL_A + 2\n",
        encoding="utf-8",
    )

    ep = _make_entrypoint(
        app_dir,
        "cb_all",
        "from python_lib import a_caller, pkg\n"
        "import python_lib.cyc_a\n"
        "def run():\n"
        "    return (a_caller.RESULT, pkg.BAR, pkg.sibling.S, "
        "python_lib.cyc_a.fa(), python_lib.cyc_a.python_lib.cyc_b.fb())\n",
    )

    bundle_shared_python(app_dir)
    shutil.rmtree(app_dir / "python_lib")
    _purge_python_lib_modules(monkeypatch)
    ns: dict[str, object] = {}
    exec(ep.read_text(encoding="utf-8"), ns)
    assert ns["run"]() == (41, 42, "s", 42, 12)  # type: ignore[operator]


def test_type_checking_only_and_lazy_imports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app_dir = tmp_path / "app"
    plib = app_dir / "python_lib"
    plib.mkdir(parents=True)
    (plib / "types_only.py").write_text(
        "import nonexistent_typing_only_dep\nclass MyType:\n    pass\n",
        encoding="utf-8",
    )
    (plib / "failing.py").write_text(
        'raise RuntimeError("boom")\n', encoding="utf-8"
    )
    (plib / "ok.py").write_text("VALUE = 7\n", encoding="utf-8")

    ep_tc = _make_entrypoint(
        app_dir,
        "cb_tc",
        "from __future__ import annotations\n"
        "from typing import TYPE_CHECKING\n"
        "if TYPE_CHECKING:\n"
        "    from python_lib.types_only import MyType\n"
        "def run(x: MyType | None = None) -> str:\n"
        "    return 'ok'\n",
    )
    ep_lazy = _make_entrypoint(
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
    assert BUNDLE_SENTINEL_NAME not in ep_tc.read_text(encoding="utf-8")
    shutil.rmtree(plib)
    _purge_python_lib_modules(monkeypatch)

    ns_tc: dict[str, object] = {}
    exec(ep_tc.read_text(encoding="utf-8"), ns_tc)
    assert ns_tc["run"]() == "ok"  # type: ignore[operator]

    ns_lazy: dict[str, object] = {}
    exec(ep_lazy.read_text(encoding="utf-8"), ns_lazy)
    assert "python_lib.failing" not in sys.modules
    assert "python_lib.ok" not in sys.modules
    assert ns_lazy["tool"](False) == 7  # type: ignore[operator]
    with pytest.raises(RuntimeError, match="boom"):
        ns_lazy["tool"](True)  # type: ignore[operator]
    assert "python_lib.failing" not in sys.modules


# ---------------------------------------------------------------------------
# Sol's __file__ review fix, InspectLoader, linecache & stale disk protection
# ---------------------------------------------------------------------------


def test_bundled_modules_expose_dunder_file_in_isolated_subprocess(
    tmp_path: Path,
) -> None:
    """Leaf modules and explicit packages expose ``__file__`` during import
    in an isolated ``python3 -I`` process with no ``python_lib/`` on disk;
    implicit namespace packages stay locationless.
    """
    app_dir = tmp_path / "app_file"
    (app_dir / "python_lib" / "pkg").mkdir(parents=True)
    (app_dir / "python_lib" / "ns").mkdir(parents=True)
    (app_dir / "python_lib" / "helper.py").write_text(
        "from pathlib import Path\n"
        "STEM = Path(__file__).stem\n"
        "FILE = __file__\n",
        encoding="utf-8",
    )
    (app_dir / "python_lib" / "pkg" / "__init__.py").write_text(
        "from pathlib import Path\n"
        "PKG_STEM = Path(__file__).stem\n"
        "PKG_FILE = __file__\n",
        encoding="utf-8",
    )
    (app_dir / "python_lib" / "ns" / "leaf.py").write_text(
        "from pathlib import Path\nLEAF_STEM = Path(__file__).stem\n",
        encoding="utf-8",
    )
    ep = _make_entrypoint(
        app_dir,
        "cb_file",
        "import python_lib.helper as helper\n"
        "import python_lib.pkg as pkg\n"
        "import python_lib.ns as ns\n"
        "import python_lib.ns.leaf as leaf\n"
        "assert helper.STEM == 'helper', helper.STEM\n"
        "assert helper.FILE == 'python_lib/helper.py', helper.FILE\n"
        "assert helper.__file__ == 'python_lib/helper.py'\n"
        "assert helper.__spec__.has_location is True\n"
        "assert pkg.PKG_STEM == '__init__', pkg.PKG_STEM\n"
        "assert pkg.PKG_FILE == 'python_lib/pkg/__init__.py', pkg.PKG_FILE\n"
        "assert pkg.__file__ == 'python_lib/pkg/__init__.py'\n"
        "assert pkg.__spec__.has_location is True\n"
        "assert leaf.LEAF_STEM == 'leaf', leaf.LEAF_STEM\n"
        "assert leaf.__file__ == 'python_lib/ns/leaf.py'\n"
        "assert leaf.__spec__.has_location is True\n"
        "assert ns.__spec__.origin is None\n"
        "assert ns.__spec__.has_location is False\n"
        "assert not hasattr(ns, '__file__')\n"
        "print('OK')\n",
    )

    bundle_shared_python(app_dir)
    bundled_src = ep.read_text(encoding="utf-8")

    empty_cwd = tmp_path / "isolated_empty_cwd"
    empty_cwd.mkdir()
    script = empty_cwd / "run_ep.py"
    script.write_text(bundled_src, encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, "-I", str(script)],
        cwd=empty_cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "OK"


def test_loader_inspect_source_and_tracebacks_ignore_stale_disk_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bundled source must win over a stale disk file at cwd/python_lib/*.py."""
    app_dir = tmp_path / "app_trace"
    plib = app_dir / "python_lib"
    plib.mkdir(parents=True)
    boom_src = 'def fail() -> None:\n    raise ValueError("BUNDLED_LINE")\n'
    (plib / "boom.py").write_text(boom_src, encoding="utf-8")
    ep = _make_entrypoint(
        app_dir,
        "cb_trace",
        "import python_lib.boom\n"
        "def run() -> None:\n"
        "    python_lib.boom.fail()\n",
    )
    bundle_shared_python(app_dir)
    bundled = ep.read_text(encoding="utf-8")
    shutil.rmtree(plib)

    stale_cwd = tmp_path / "stale_cwd"
    (stale_cwd / "python_lib").mkdir(parents=True)
    (stale_cwd / "python_lib" / "boom.py").write_text(
        'def fail() -> None:\n    raise ValueError("STALE_DISK_LINE")\n',
        encoding="utf-8",
    )
    monkeypatch.chdir(stale_cwd)
    _purge_python_lib_modules(monkeypatch)
    linecache.cache.pop("python_lib/boom.py", None)

    ns: dict[str, object] = {}
    exec(bundled, ns)

    finder = next(
        f for f in sys.meta_path if getattr(f, "_cxas_meta_finder", False)
    )
    assert isinstance(finder, importlib.abc.MetaPathFinder)
    assert isinstance(finder, importlib.abc.InspectLoader)
    assert finder.get_source("python_lib.boom") == boom_src
    assert finder.get_source("python_lib") == ""
    assert finder.is_package("python_lib") is True
    assert finder.is_package("python_lib.boom") is False
    with pytest.raises(ImportError):
        finder.get_source("python_lib.unknown")
    with pytest.raises(ImportError):
        finder.is_package("python_lib.unknown")

    boom_mod = sys.modules["python_lib.boom"]
    assert boom_mod.__file__ == "python_lib/boom.py"
    assert boom_mod.__spec__ is not None
    assert boom_mod.__spec__.has_location is True

    linecache.checkcache()
    assert inspect.getsource(boom_mod) == boom_src
    assert "BUNDLED_LINE" in inspect.getsource(boom_mod.fail)
    assert "STALE_DISK_LINE" not in inspect.getsource(boom_mod)

    try:
        ns["run"]()  # type: ignore[operator]
    except ValueError:
        formatted = traceback.format_exc()
    else:
        pytest.fail("Expected ValueError from python_lib.boom.fail()")
    assert "BUNDLED_LINE" in formatted
    assert "STALE_DISK_LINE" not in formatted


def test_loader_direct_import_is_noop(monkeypatch: pytest.MonkeyPatch) -> None:
    _purge_python_lib_modules(monkeypatch)
    before = list(sys.meta_path)
    loader_mod = importlib.import_module(
        "cxas_scrapi.core.python_bundler._loader"
    )
    importlib.reload(loader_mod)
    assert list(sys.meta_path) == before
    assert loader_mod._CXAS_SHARED_BUNDLE.MODULES == ()
    assert not hasattr(loader_mod._CXAS_SHARED_BUNDLE, "_Finder")
    assert not hasattr(loader_mod._CXAS_SHARED_BUNDLE, "_install")
    assert not hasattr(loader_mod._CXAS_SHARED_BUNDLE, "_abc")


# ---------------------------------------------------------------------------
# Pooled sandbox reloads, transitions, transitive invalidation, & NAMESPACES
# ---------------------------------------------------------------------------


def test_pooled_sandbox_two_digests_stale_attrs_and_lazy_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app1 = tmp_path / "app1"
    app2 = tmp_path / "app2"
    for ad in (app1, app2):
        (ad / "python_lib").mkdir(parents=True)
    (app1 / "python_lib" / "__init__.py").write_text(
        "PKG_SECRET_A = 'pkg-a'\n", encoding="utf-8"
    )
    (app1 / "python_lib" / "cfg.py").write_text(
        "VAL = 1\nTENANT_A_SECRET = 'sec-a'\n", encoding="utf-8"
    )
    (app1 / "python_lib" / "lazy_only.py").write_text(
        "LAZY = 'ok'\n", encoding="utf-8"
    )
    (app2 / "python_lib" / "__init__.py").write_text(
        "BRAND = 'B'\n", encoding="utf-8"
    )
    (app2 / "python_lib" / "cfg.py").write_text("VAL = 2\n", encoding="utf-8")

    ep1 = _make_entrypoint(
        app1,
        "cb1",
        "import python_lib.cfg\n"
        "def run():\n"
        "    import python_lib.lazy_only\n"
        "    return (python_lib.cfg.VAL, "
        "getattr(python_lib.cfg, 'TENANT_A_SECRET', None), "
        "getattr(python_lib, 'PKG_SECRET_A', None), "
        "python_lib.lazy_only.LAZY)\n",
    )
    ep2 = _make_entrypoint(
        app2,
        "cb1",
        "import python_lib.cfg\n"
        "def run():\n"
        "    return (python_lib.cfg.VAL, "
        "getattr(python_lib.cfg, 'TENANT_A_SECRET', None), "
        "getattr(python_lib, 'PKG_SECRET_A', None))\n",
    )
    bundle_shared_python(app1)
    bundle_shared_python(app2)

    _purge_python_lib_modules(monkeypatch)
    ns1: dict[str, object] = {}
    ns2: dict[str, object] = {}
    exec(ep1.read_text(encoding="utf-8"), ns1)
    exec(ep2.read_text(encoding="utf-8"), ns2)

    finders = [
        f for f in sys.meta_path if getattr(f, "_cxas_meta_finder", False)
    ]
    assert len(finders) == 1
    assert ns2["run"]() == (2, None, None)  # type: ignore[operator]
    assert ns1["run"]() == (2, None, None, "ok")  # type: ignore[operator]


def test_pooled_sandbox_package_leaf_and_namespace_transitions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _build(root: Path, files: dict[str, str], ep_src: str) -> str:
        for rel, body in files.items():
            p = root / "python_lib" / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(body, encoding="utf-8")
        ep = _make_entrypoint(root, "cb", ep_src)
        bundle_shared_python(root)
        text = ep.read_text(encoding="utf-8")
        shutil.rmtree(root / "python_lib")
        return text

    # Package -> leaf (different & identical source) and leaf -> package / ns
    src_pkg = _build(
        tmp_path / "pkg",
        {"foo/__init__.py": 'X = 1\nPKG = "yes"\n', "foo/bar.py": "BAR = 9\n"},
        "import python_lib.foo\nimport python_lib.foo.bar\n"
        "def run(): return (python_lib.foo.X, python_lib.foo.bar.BAR)\n",
    )
    src_leaf = _build(
        tmp_path / "leaf",
        {"foo.py": "X = 1\n"},
        "import python_lib.foo as foo\n"
        "def run(): return (foo.X, hasattr(foo, '__path__'), "
        "hasattr(foo, 'bar'), getattr(foo, 'PKG', None))\n",
    )
    src_ns = _build(
        tmp_path / "ns",
        {"foo/sub.py": "SUB = 77\n"},
        "import python_lib.foo as foo\nimport python_lib.foo.sub as sub\n"
        "def run(): return (sub.SUB, hasattr(foo, '__path__'), "
        "foo.__spec__.origin, getattr(foo, 'PKG', None), "
        "hasattr(foo, '__file__'))\n",
    )

    _purge_python_lib_modules(monkeypatch)
    for src, expected in (
        (src_pkg, (1, 9)),
        (src_leaf, (1, False, False, None)),
        (src_ns, (77, True, None, None, False)),
        (src_pkg, (1, 9)),
        (src_ns, (77, True, None, None, False)),
    ):
        ns: dict[str, object] = {}
        exec(src, ns)
        assert ns["run"]() == expected  # type: ignore[operator]


def test_pooled_sandbox_warm_reload_transitive_and_circular_invalidation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _build_chain(root: Path, val: int) -> str:
        plib = root / "python_lib"
        plib.mkdir(parents=True)
        (plib / "base.py").write_text(f"VALUE = {val}\n", encoding="utf-8")
        (plib / "mid.py").write_text(
            "from .base import VALUE\n", encoding="utf-8"
        )
        (plib / "top.py").write_text(
            "from .mid import VALUE\n", encoding="utf-8"
        )
        (plib / "other.py").write_text("OTHER = 42\n", encoding="utf-8")
        (plib / "cyc_a.py").write_text(
            f"SEED = {val}\nfrom . import cyc_b\n"
            "def read(): return (SEED, cyc_b.COPY)\n",
            encoding="utf-8",
        )
        (plib / "cyc_b.py").write_text(
            "from . import cyc_a\nCOPY = cyc_a.SEED\n", encoding="utf-8"
        )
        ep = _make_entrypoint(
            root,
            "cb",
            "from python_lib import base, cyc_a, other, top\n"
            "def run(): return (base.VALUE, top.VALUE, other.OTHER, "
            "cyc_a.read())\n",
        )
        bundle_shared_python(root)
        src = ep.read_text(encoding="utf-8")
        shutil.rmtree(plib)
        return src

    src_v1 = _build_chain(tmp_path / "v1", 1)
    src_v2 = _build_chain(tmp_path / "v2", 2)

    _purge_python_lib_modules(monkeypatch)
    ns1: dict[str, object] = {}
    exec(src_v1, ns1)
    assert ns1["run"]() == (1, 1, 42, (1, 1))  # type: ignore[operator]
    old_other = sys.modules["python_lib.other"]

    ns2: dict[str, object] = {}
    exec(src_v2, ns2)
    assert ns2["run"]() == (2, 2, 42, (2, 2))  # type: ignore[operator]
    assert sys.modules["python_lib.other"] is old_other


def test_direct_and_nested_namespace_packages_bundle_and_execute(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Direct root + nested namespace packages without __init__.py
    app = tmp_path / "app_ns"
    (app / "python_lib" / "ns").mkdir(parents=True)
    (app / "python_lib" / "ns" / "unused.py").write_text(
        "U = 1\n", encoding="utf-8"
    )
    ep_root = _make_entrypoint(
        app,
        "cb_root",
        "import python_lib\n"
        "def run(): return (hasattr(python_lib, '__path__'), "
        "python_lib.__spec__.origin)\n",
    )
    ep_sub = _make_entrypoint(
        app,
        "cb_sub",
        "from python_lib import ns\n"
        "def run(): return (hasattr(ns, '__path__'), ns.__spec__.origin)\n",
    )
    results = bundle_shared_python(app)
    assert results[str(ep_root)] > 0
    assert results[str(ep_sub)] > 0

    src_root = ep_root.read_text(encoding="utf-8")
    src_sub = ep_sub.read_text(encoding="utf-8")
    assert "    MODULES = ()\n" in src_root
    assert "    NAMESPACES = ('python_lib',)\n" in src_root

    insp_sub = inspect_shared_bundle(src_sub, ep_sub)
    assert insp_sub.error is None
    assert {"python_lib", "python_lib.ns"} <= insp_sub.ancestor_packages

    shutil.rmtree(app / "python_lib")
    for src in (src_root, src_sub):
        _purge_python_lib_modules(monkeypatch)
        ns: dict[str, object] = {}
        exec(src, ns)
        assert ns["run"]() == (True, None)  # type: ignore[operator]

    # 2. Explicit root __init__.py + namespace subpackage
    app_mixed = tmp_path / "app_mixed"
    (app_mixed / "python_lib" / "ns").mkdir(parents=True)
    (app_mixed / "python_lib" / "__init__.py").write_text(
        'ROOT_TAG = "explicit"\n', encoding="utf-8"
    )
    (app_mixed / "python_lib" / "ns" / "unused.py").write_text(
        "U = 1\n", encoding="utf-8"
    )
    ep_mix = _make_entrypoint(
        app_mixed,
        "cb_mix",
        "import python_lib.ns\n"
        "def run(): return (python_lib.ROOT_TAG, "
        "hasattr(python_lib.ns, '__path__'), python_lib.ns.__spec__.origin)\n",
    )
    bundle_shared_python(app_mixed)
    src_mix = ep_mix.read_text(encoding="utf-8")
    insp_mix = inspect_shared_bundle(src_mix, ep_mix)
    assert insp_mix.error is None
    assert insp_mix.bundled_modules == frozenset({"python_lib"})
    assert {"python_lib", "python_lib.ns"} <= insp_mix.ancestor_packages

    shutil.rmtree(app_mixed / "python_lib")
    _purge_python_lib_modules(monkeypatch)
    ns_mix: dict[str, object] = {}
    exec(src_mix, ns_mix)
    assert ns_mix["run"]() == ("explicit", True, None)  # type: ignore[operator]


# ---------------------------------------------------------------------------
# Tamper detection, legacy loader suffix seam, security, and size budgets
# ---------------------------------------------------------------------------


def test_legacy_loader_suffix_digest_seam(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Registered legacy loader suffixes pass inspection; 1-char tampers fail."""
    _app_dir, ep, bundled = _bundled_tricky_app(tmp_path)
    legacy_suffix = (
        "\n"
        "    @staticmethod\n"
        "    def _legacy_install() -> None:\n"
        "        pass\n"
        "    _legacy_install()\n"
        "    del _legacy_install\n"
    )
    legacy_digest = hashlib.sha256(legacy_suffix.encode("utf-8")).hexdigest()

    # Replace current loader suffix after `NAMESPACES = ()\n` with legacy suffix
    ns_marker = "    NAMESPACES = ()\n"
    idx = bundled.index(ns_marker) + len(ns_marker)
    block_end = bundled.index(ENTRYPOINT_SRC)
    legacy_bundled = bundled[:idx] + legacy_suffix + bundled[block_end:]

    # Rejected before registering legacy digest
    assert inspect_shared_bundle(legacy_bundled, ep).error is not None

    # Accepted once legacy digest is registered
    monkeypatch.setattr(
        _codec, "_LEGACY_LOADER_SUFFIX_DIGESTS", frozenset({legacy_digest})
    )
    insp_ok = inspect_shared_bundle(legacy_bundled, ep)
    assert insp_ok.has_bundle
    assert insp_ok.error is None
    assert insp_ok.bundled_modules == {"python_lib", "python_lib.tricky"}

    # 1-character tamper inside the legacy suffix still fails
    tampered_legacy = legacy_bundled.replace(
        "        pass\n", "        pass \n", 1
    )
    assert inspect_shared_bundle(tampered_legacy, ep).error is not None


@pytest.mark.parametrize(
    ("case_id", "mutator"),
    [
        (
            "tampered_source",
            lambda b: b.replace('"a": "x"', '"a": "HACKED"', 1),
        ),
        (
            "tampered_per_module_digest",
            lambda b: re.sub(
                r"('python_lib/tricky\.py', ')[0-9a-f]{64}'",
                r"\g<1>" + "0" * 64 + "'",
                b,
                count=1,
            ),
        ),
        (
            "header_comment",
            lambda b: b.replace(
                "    MODULES = (", "    # hotfix\n    MODULES = (", 1
            ),
        ),
        (
            "loader_comment",
            lambda b: b.replace(
                "    del _abc, _Finder, _install",
                "    # hotfix\n    del _abc, _Finder, _install",
                1,
            ),
        ),
        (
            "loader_injected_stmt",
            lambda b: b.replace(
                "    del _abc, _Finder, _install",
                "    HOTFIX = 1\n    del _abc, _Finder, _install",
                1,
            ),
        ),
        (
            "loader_missing_del",
            lambda b: b.replace("    del _abc, _Finder, _install\n", "", 1),
        ),
        (
            "loader_wrong_compile_mode",
            lambda b: b.replace(
                'compile(src, fn, "exec")', 'compile(src, fn, "eval")', 1
            ),
        ),
        (
            "class_base",
            lambda b: b.replace(
                f"class {BUNDLE_SENTINEL_NAME}:",
                f"class {BUNDLE_SENTINEL_NAME}(object):",
                1,
            ),
        ),
        (
            "class_decorator",
            lambda b: b.replace(
                f"class {BUNDLE_SENTINEL_NAME}:",
                f"@staticmethod\nclass {BUNDLE_SENTINEL_NAME}:",
                1,
            ),
        ),
        (
            "short_digest",
            lambda b: re.sub(
                r'(    DIGEST = "[0-9a-f]{16})[0-9a-f]{48}"',
                r'\1"',
                b,
                count=1,
            ),
        ),
        (
            "mismatched_is_pkg",
            lambda b: b.replace(
                "('python_lib.tricky', False,",
                "('python_lib.tricky', True,",
                1,
            ),
        ),
        (
            "duplicate_module_entry",
            lambda b: re.sub(
                r"(        \('python_lib\.tricky',[^\n]+\n)",
                r"\1\1",
                b,
                count=1,
            ),
        ),
        (
            "leading_slash_filename",
            lambda b: b.replace("'python_lib/tricky.py'", "'/tmp/evil.py'", 1),
        ),
        (
            "duplicate_bundle_class",
            lambda b: _extract_bundle_block(b) + b,
        ),
        (
            "stray_sentinel_ref",
            lambda b: b + f'\n{BUNDLE_SENTINEL_NAME} = "x"\n',
        ),
        (
            "unparsable_block",
            lambda b: b.replace(
                "    NAMESPACES = ()", "    NAMESPACES = ((", 1
            ),
        ),
    ],
)
def test_tampered_bundles_rejected_by_inspect_and_rebundle(
    tmp_path: Path, case_id: str, mutator: object
) -> None:
    app_dir, ep, bundled = _bundled_tricky_app(tmp_path / case_id)
    tampered = mutator(bundled)  # type: ignore[operator]
    assert tampered != bundled

    insp = inspect_shared_bundle(tampered, ep)
    assert insp.has_bundle is True
    assert insp.error is not None

    ep.write_text(tampered, encoding="utf-8")
    with pytest.raises(BundleDigestMismatchError):
        bundle_shared_python(app_dir)
    assert ep.read_text(encoding="utf-8") == tampered


def test_swapped_digest_and_tampered_namespaces_rejected(
    tmp_path: Path,
) -> None:
    app_dir = tmp_path / "app"
    (app_dir / "python_lib").mkdir(parents=True)
    (app_dir / "python_lib" / "mod_a.py").write_text(
        "A = 1\n", encoding="utf-8"
    )
    (app_dir / "python_lib" / "mod_b.py").write_text(
        "B = 2\n", encoding="utf-8"
    )
    ep_a = _make_entrypoint(app_dir, "cb_a", "import python_lib.mod_a\n")
    ep_b = _make_entrypoint(app_dir, "cb_b", "import python_lib.mod_b\n")
    bundle_shared_python(app_dir)

    text_a = ep_a.read_text(encoding="utf-8")
    text_b = ep_b.read_text(encoding="utf-8")
    swapped = text_a.replace(text_a.splitlines()[1], text_b.splitlines()[1], 1)
    assert inspect_shared_bundle(swapped, ep_a).error is not None

    # Namespace tamper cases (invalid name, traversal, non-tuple, duplicate, empty, colliding)
    ep_ns = _make_entrypoint(app_dir, "cb_ns", "import python_lib\n")
    bundle_shared_python(app_dir)
    ns_src = ep_ns.read_text(encoding="utf-8")
    for bad_ns in (
        "('os',)",
        "('python_lib..evil',)",
        "('python_lib/ns',)",
        "['python_lib']",
        "(123,)",
        "('python_lib', 'python_lib')",
        "()",
    ):
        mutated = ns_src.replace("('python_lib',)", bad_ns, 1)
        assert inspect_shared_bundle(mutated, ep_ns).error is not None

    colliding = text_a.replace(
        "    NAMESPACES = ()\n", "    NAMESPACES = ('python_lib.mod_a',)\n", 1
    )
    assert inspect_shared_bundle(colliding, ep_a).error is not None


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
    assert bundle_shared_python(app_dir)[str(cb)] == MAX_BUNDLE_BYTES_PER_FILE

    (app_dir / "python_lib" / "big.py").write_text(
        "X = '" + ("a" * (pad + 1)) + "'\n", encoding="utf-8"
    )
    with pytest.raises(BundleSizeError):
        bundle_shared_python(app_dir)


def test_syntax_utf8_and_symlink_security_rejected(tmp_path: Path) -> None:
    # 1. Shared module SyntaxError & compile-time `return 1`
    for bad_src in ("def broken(:\n    pass\n", "return 1\n"):
        app = tmp_path / f"syn_{hash(bad_src)}"
        (app / "python_lib").mkdir(parents=True)
        (app / "python_lib" / "bad.py").write_text(bad_src, encoding="utf-8")
        ep = _make_entrypoint(app, "cb1", "import python_lib.bad\n")
        with pytest.raises(PythonBundlerError, match="not valid Python"):
            synthesize_python_env_files(app)
        with pytest.raises(PythonBundlerError, match="not valid Python"):
            bundle_shared_python(app)
        assert ep.read_text(encoding="utf-8") == "import python_lib.bad\n"

    # 2. Entrypoint SyntaxError & compile-time `return 1` (inline + native)
    app_ep = tmp_path / "ep_bad"
    (app_ep / "python_lib").mkdir(parents=True)
    (app_ep / "python_lib" / "ok.py").write_text("X = 1\n", encoding="utf-8")
    _make_entrypoint(app_ep, "cb1", "import python_lib.ok\nreturn 1\n")
    with pytest.raises(PythonBundlerError, match="not valid Python"):
        bundle_shared_python(app_ep, native_python_env=False)
    with pytest.raises(PythonBundlerError, match="not valid Python"):
        bundle_shared_python(app_ep, native_python_env=True)

    # 3. Non-UTF-8 python_lib file
    app_enc = tmp_path / "enc_bad"
    (app_enc / "python_lib").mkdir(parents=True)
    (app_enc / "python_lib" / "raw.py").write_bytes(b"\xff\xfe\x00invalid\n")
    _make_entrypoint(app_enc, "cb1", "import python_lib.raw\n")
    with pytest.raises(PythonBundlerError, match="not valid UTF-8"):
        bundle_shared_python(app_enc)

    # 4. Symlinks in python_lib and symlinked entrypoint outside app_dir
    secret = tmp_path / "outside_secret.py"
    secret.write_text("SECRET = 'LEAK'\n", encoding="utf-8")
    app_sym = tmp_path / "sym"
    (app_sym / "python_lib").mkdir(parents=True)
    os.symlink(secret, app_sym / "python_lib" / "leak.py")
    _make_entrypoint(app_sym, "cb1", "import python_lib.leak\n")
    with pytest.raises(PythonBundlerError):
        bundle_shared_python(app_sym)
    with pytest.raises(PythonBundlerError):
        synthesize_python_env_files(app_sym)

    app_ep_sym = tmp_path / "ep_sym"
    (app_ep_sym / "python_lib").mkdir(parents=True)
    (app_ep_sym / "python_lib" / "u.py").write_text("X = 1\n", encoding="utf-8")
    ep_link = _make_entrypoint(app_ep_sym, "cb1", "import python_lib.u\n")
    ep_link.unlink()
    os.symlink(secret, ep_link)
    with pytest.raises(PythonBundlerError):
        bundle_shared_python(app_ep_sym)
    assert secret.read_text(encoding="utf-8") == "SECRET = 'LEAK'\n"


def test_unresolved_transitive_python_lib_imports_rejected_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Missing transitive modules fail build while exported attributes succeed."""
    # 1. Missing relative module: helper -> from .missing import VALUE
    app_miss = tmp_path / "app_miss"
    (app_miss / "python_lib").mkdir(parents=True)
    (app_miss / "python_lib" / "helper.py").write_text(
        "from .missing import VALUE\n", encoding="utf-8"
    )
    ep_src = (
        "import python_lib.helper\ndef run(): return python_lib.helper.VALUE\n"
    )
    ep_miss = _make_entrypoint(app_miss, "cb_miss", ep_src)
    with pytest.raises(
        PythonBundlerError,
        match=r"Unresolved shared Python import 'python_lib\.missing'",
    ):
        bundle_shared_python(app_miss)
    assert ep_miss.read_text(encoding="utf-8") == ep_src

    # 2. Exported attribute from existing module: helper -> from .base import VALUE
    app_attr = tmp_path / "app_attr"
    (app_attr / "python_lib").mkdir(parents=True)
    (app_attr / "python_lib" / "base.py").write_text(
        "VALUE = 99\n", encoding="utf-8"
    )
    (app_attr / "python_lib" / "helper.py").write_text(
        "from .base import VALUE\n", encoding="utf-8"
    )
    ep_attr = _make_entrypoint(app_attr, "cb_attr", ep_src)
    assert bundle_shared_python(app_attr)[str(ep_attr)] > 0
    shutil.rmtree(app_attr / "python_lib")
    _purge_python_lib_modules(monkeypatch)
    ns_attr: dict[str, object] = {}
    exec(ep_attr.read_text(encoding="utf-8"), ns_attr)
    assert ns_attr["run"]() == 99  # type: ignore[operator]

    # 3. `from . import missing` inside namespace package (no __init__.py) fails
    app_ns = tmp_path / "app_ns_miss"
    (app_ns / "python_lib" / "ns").mkdir(parents=True)
    (app_ns / "python_lib" / "ns" / "helper.py").write_text(
        "from . import missing\n", encoding="utf-8"
    )
    ep_ns_src = "import python_lib.ns.helper\n"
    ep_ns = _make_entrypoint(app_ns, "cb_ns", ep_ns_src)
    with pytest.raises(
        PythonBundlerError,
        match=r"Unresolved shared Python import 'python_lib\.ns\.missing'",
    ):
        bundle_shared_python(app_ns)
    assert ep_ns.read_text(encoding="utf-8") == ep_ns_src

    # 4. `from . import EXPORTED_CONST` when pkg/__init__.py exists succeeds
    app_pkg = tmp_path / "app_pkg_const"
    (app_pkg / "python_lib" / "pkg").mkdir(parents=True)
    (app_pkg / "python_lib" / "pkg" / "__init__.py").write_text(
        "EXPORTED_CONST = 7\n", encoding="utf-8"
    )
    (app_pkg / "python_lib" / "pkg" / "helper.py").write_text(
        "from . import EXPORTED_CONST\n", encoding="utf-8"
    )
    ep_pkg = _make_entrypoint(
        app_pkg,
        "cb_pkg",
        "import python_lib.pkg.helper as h\ndef run(): return h.EXPORTED_CONST\n",
    )
    assert bundle_shared_python(app_pkg)[str(ep_pkg)] > 0
    shutil.rmtree(app_pkg / "python_lib")
    _purge_python_lib_modules(monkeypatch)
    ns_pkg: dict[str, object] = {}
    exec(ep_pkg.read_text(encoding="utf-8"), ns_pkg)
    assert ns_pkg["run"]() == 7  # type: ignore[operator]

    # 5. Relative import escaping above top-level python_lib fails
    app_esc = tmp_path / "app_esc"
    (app_esc / "python_lib").mkdir(parents=True)
    (app_esc / "python_lib" / "helper.py").write_text(
        "from ..escaped import X\n", encoding="utf-8"
    )
    ep_esc = _make_entrypoint(app_esc, "cb_esc", "import python_lib.helper\n")
    with pytest.raises(
        PythonBundlerError,
        match=r"Unresolved shared Python import '\.\.escaped'",
    ):
        bundle_shared_python(app_esc)
    assert ep_esc.read_text(encoding="utf-8") == "import python_lib.helper\n"


def test_optional_try_except_import_error_bundling_and_fallback(
    tmp_path: Path,
) -> None:
    """`try/except ImportError` imports succeed when missing, bundle when present."""
    ep_src = (
        "try:\n"
        "    import python_lib.optional as opt\n"
        "    VAL1 = opt.VALUE\n"
        "except ImportError:\n"
        "    VAL1 = 'fallback1'\n"
        "try:\n"
        "    from python_lib.opt2 import X as VAL2\n"
        "except ModuleNotFoundError:\n"
        "    VAL2 = 'fallback2'\n"
        "print(f'{VAL1}:{VAL2}')\n"
    )

    # 1. Optional modules missing -> builds cleanly, isolated python -I uses fallbacks
    app_miss = tmp_path / "app_opt_miss"
    (app_miss / "python_lib").mkdir(parents=True)
    ep_miss = _make_entrypoint(app_miss, "cb_opt", ep_src)
    assert bundle_shared_python(app_miss)[str(ep_miss)] == 0
    shutil.rmtree(app_miss / "python_lib")
    proc_miss = subprocess.run(
        [sys.executable, "-I", str(ep_miss)],
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc_miss.stdout.strip() == "fallback1:fallback2"

    # 2. Optional module present -> IS bundled and imported in isolated python -I
    app_present = tmp_path / "app_opt_present"
    (app_present / "python_lib").mkdir(parents=True)
    (app_present / "python_lib" / "optional.py").write_text(
        "VALUE = 'bundled'\n", encoding="utf-8"
    )
    ep_present = _make_entrypoint(app_present, "cb_opt", ep_src)
    assert bundle_shared_python(app_present)[str(ep_present)] > 0
    shutil.rmtree(app_present / "python_lib")
    proc_present = subprocess.run(
        [sys.executable, "-I", str(ep_present)],
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc_present.stdout.strip() == "bundled:fallback2"

    # 3. Missing required fallback inside `except ImportError:` still fails
    app_bad_fb = tmp_path / "app_bad_fb"
    (app_bad_fb / "python_lib").mkdir(parents=True)
    _make_entrypoint(
        app_bad_fb,
        "cb_fb",
        "try:\n"
        "    import python_lib.optional\n"
        "except ImportError:\n"
        "    import python_lib.missing_fallback\n",
    )
    with pytest.raises(
        PythonBundlerError,
        match=r"Unresolved shared Python import 'python_lib\.missing_fallback'",
    ):
        bundle_shared_python(app_bad_fb)


def test_native_python_env_rejects_missing_transitive_and_allows_optional(
    tmp_path: Path,
) -> None:
    """`native_python_env=True` validates required transitive imports too."""
    app_bad = tmp_path / "app_native_bad"
    (app_bad / "python_lib").mkdir(parents=True)
    (app_bad / "python_lib" / "helper.py").write_text(
        "from .missing import VALUE\n", encoding="utf-8"
    )
    _make_entrypoint(app_bad, "cb_native", "import python_lib.helper\n")
    with pytest.raises(
        PythonBundlerError,
        match=r"Unresolved shared Python import 'python_lib\.missing'",
    ):
        bundle_shared_python(app_bad, native_python_env=True)

    app_opt = tmp_path / "app_native_opt"
    (app_opt / "python_lib").mkdir(parents=True)
    (app_opt / "python_lib" / "helper.py").write_text(
        "try:\n"
        "    from .optional import VALUE\n"
        "except ImportError:\n"
        "    VALUE = 1\n",
        encoding="utf-8",
    )
    ep_opt = _make_entrypoint(
        app_opt, "cb_native_opt", "import python_lib.helper\n"
    )
    assert bundle_shared_python(app_opt, native_python_env=True) == {
        str(ep_opt): 0
    }
    assert BUNDLE_SENTINEL_NAME not in ep_opt.read_text(encoding="utf-8")
