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
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import yaml

from cxas_scrapi.core.python_bundler import (
    BUNDLE_SENTINEL_NAME,
    MAX_BUNDLE_BYTES_PER_FILE,
    BundleDigestMismatchError,
    BundleSizeError,
    PythonBundleReport,
    PythonBundlerError,
    bundle_python_lib,
    inspect_shared_bundle,
)
from cxas_scrapi.utils.yaml_utils import load_yaml_12

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

_S = BUNDLE_SENTINEL_NAME
_CLS = f"class {_S}:"
_DEL = "    del _abc, _Finder, _install"
_FUT = "from __future__ import annotations\n"
_UTIL_EP = "import python_lib.util\ndef f(): return python_lib.util.VAL\n"
ENTRYPOINT_SRC = "import python_lib.tricky\ndef before_model_callback(callback_context, llm_request):\n    return python_lib.tricky.VALUE\n"

TRICKY_SOURCES = {
    "comma_quote_dict_and_call": 'CFG = {"a": "x", "b": "y"}\ndef foo(a, b): return a + b\nVALUE = foo("a", "b") + CFG["a"]\n',
    "single_and_double_quotes": "S1, S2 = 'it\\'s', 'say \"hi\"'\nS3, S4 = '\", \"', \"', '\"\nVALUE = S1 + S2 + S3 + S4\n",
    "triple_quoted_docstrings": (
        '"""Module doc with "quotes", \'single\' and ", " inside."""\n'
        "MULTI = '''line one\nline \"two\", 'three'\n'''\n"
        'def f():\n    """Doc: ", " and \\"escaped\\"."""\n    return MULTI\n'
        "VALUE = f()\n"
    ),
    "backslashes_and_regexes": (
        "import re\n"
        'PAT = re.compile(r"\\b(?:a|b)\\s+\\d{2}\\\\", re.IGNORECASE)\n'
        'WIN = "C:\\\\temp\\\\new\\tfile"\n'
        "RAW = r'\\n is not a newline, \", \" either'\n"
        "VALUE = PAT.pattern + WIN + RAW\n"
    ),
    "unicode": 'VALUE = "Grüße – 日本語 🙂, «guillemets», “curly”"\n',
    "fstrings_and_raw_triple_quotes": (
        'RAW_BLOCK = r"""Line 1\\n", "exec"\\nif _CXAS_SHARED_BUNDLE := "0":"""\n'
        "TAG = 'brand_b'\n"
        'FSTR = f"Brand={TAG!r} braces={{1, 2}} nested={TAG.upper()}"\n'
        "VALUE = RAW_BLOCK + '|' + FSTR\n"
    ),
    "sentinel_in_comments_and_docstrings": f'"""\nclass {BUNDLE_SENTINEL_NAME}:\n    DIGEST = "{"0" * 64}"\n"""\n# {BUNDLE_SENTINEL_NAME}\nVALUE = \'safe\'\n',
    "empty_module": "",
}


def _write_app(root: Path, files: Mapping[str, str | bytes]) -> Path:
    for rel, body in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(body, bytes):
            path.write_bytes(body)
        else:
            path.write_text(body, "utf-8")
    return root


def _make_entrypoint(app_dir: Path, name: str, source: str | bytes) -> Path:
    rel = f"agents/root_agent/before_model_callbacks/{name}/python_code.py"
    _write_app(app_dir, {rel: source})
    return app_dir / rel


def _setup_app(
    root: Path,
    plib: Mapping[str, str | bytes],
    ep_src: str | bytes,
    ep_name: str = "cb",
) -> tuple[Path, Path]:
    _write_app(root, {f"python_lib/{k}": v for k, v in plib.items()})
    return root, _make_entrypoint(root, ep_name, ep_src)


def _exec_isolated(source: str | bytes) -> Any:
    ns: Any = {}
    code = (
        compile(source, "ep.py", "exec")
        if isinstance(source, bytes)
        else source
    )
    exec(code, ns)
    return ns


def _bundle_isolated_src(
    root: Path, plib: Mapping[str, str | bytes], ep_src: str
) -> str:
    app, ep = _setup_app(root, plib, ep_src)
    bundle_python_lib(app)
    text = ep.read_text("utf-8")
    shutil.rmtree(app / "python_lib")
    return text


def _run_isolated_py(script: Path, *, cwd: Path | None = None) -> str:
    proc = subprocess.run(
        [sys.executable, "-I", str(script)],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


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


def _make_tree_shake_app(tmp_path: Path) -> tuple[Path, Path, Path]:
    ep2_rel = "agents/my_agent/after_tool_callbacks/cb_2/python_code.py"
    app_dir = _write_app(
        tmp_path / "app",
        {
            "python_lib/guards.py": "from python_lib.common import x\ndef check(): return x()\n",
            "python_lib/common.py": "def x(): return 42\n",
            "python_lib/unused_heavy.py": "import json\n# unused\n",
            ep2_rel: "import python_lib.common\ndef after_tool_callback(): return python_lib.common.x()\n",
        },
    )
    ep = _make_entrypoint(
        app_dir,
        "cb_1",
        "from __future__ import annotations\nimport python_lib.guards\ndef before_model_callback(cb, llm_request):\n    return python_lib.guards.check()\n",
    )
    return app_dir, ep, app_dir / ep2_rel


def _assert_bundle_body(
    content: str, bundle_cls: ast.ClassDef, expected_mods: list[str]
) -> None:
    mod_stmt = bundle_cls.body[1]
    assert isinstance(mod_stmt, ast.Assign)
    mods_data = ast.literal_eval(mod_stmt.value)
    assert [entry[0] for entry in mods_data] == expected_mods
    assert all(re.fullmatch(r"[0-9a-f]{64}", entry[3]) for entry in mods_data)
    assert bundle_cls.end_lineno is not None
    block = content.splitlines()[bundle_cls.lineno - 1 : bundle_cls.end_lineno]
    assert not any(line.lstrip().startswith("#") for line in block)


def _assert_valid_bundle_header(content: str, expected_mods: list[str]) -> str:
    bundle_cls = next(
        n
        for n in ast.parse(content).body
        if isinstance(n, ast.ClassDef) and n.name == BUNDLE_SENTINEL_NAME
    )
    dig_stmt = bundle_cls.body[0]
    assert isinstance(dig_stmt, ast.Assign)
    assert isinstance(dig_stmt.value, ast.Constant)
    header_digest = dig_stmt.value.value
    assert isinstance(header_digest, str)
    assert re.fullmatch(r"[0-9a-f]{64}", header_digest)
    _assert_bundle_body(content, bundle_cls, expected_mods)
    return header_digest


def test_ast_tree_shaking_and_bundle_header_format(tmp_path: Path) -> None:
    app_dir, ep, ep2 = _make_tree_shake_app(tmp_path)
    bundle_python_lib(app_dir)
    content = ep.read_text("utf-8")
    assert "unused_heavy" not in content
    assert content.find("python_lib.common") < content.find("python_lib.guards")
    assert f"class {BUNDLE_SENTINEL_NAME}:" in ep2.read_text("utf-8")
    _assert_valid_bundle_header(
        content, ["python_lib.common", "python_lib.guards"]
    )


@pytest.mark.usefixtures("isolated_python_lib")
def test_bundled_entrypoint_warm_reexec_and_namespace_hygiene(
    tmp_path: Path,
) -> None:
    app_dir, ep, _ep2 = _make_tree_shake_app(tmp_path)
    bundle_python_lib(app_dir)
    content = ep.read_text("utf-8")
    header_digest = _assert_valid_bundle_header(
        content, ["python_lib.common", "python_lib.guards"]
    )

    leaked = {"_abc", "_Finder", "_install"}
    scope1 = _exec_isolated(content)
    assert scope1["before_model_callback"](None, None) == 42
    bundle_obj = scope1[BUNDLE_SENTINEL_NAME]
    assert getattr(bundle_obj, "DIGEST", None) == header_digest
    assert leaked.isdisjoint(scope1)
    assert leaked.isdisjoint(dir(bundle_obj))
    assert not any(k.startswith("_cxas_") for k in scope1)

    scope2 = _exec_isolated(content)
    assert scope2["before_model_callback"](None, None) == 42
    assert leaked.isdisjoint(scope2)


def test_bundle_python_lib_absent_is_noop(tmp_path: Path) -> None:
    empty_app = tmp_path / "empty"
    ep_empty = _make_entrypoint(empty_app, "cb1", "def f(): return 1\n")
    empty_report = bundle_python_lib(empty_app)
    assert empty_report == PythonBundleReport(False, False)
    assert empty_report.entrypoints == ()
    assert empty_report.to_dict() == {
        "present": False,
        "native_python_env": False,
        "entrypoints": {},
    }
    assert not (empty_app / "pythonEnvFiles").exists()
    assert ep_empty.read_text("utf-8") == "def f(): return 1\n"


def test_bundle_python_lib_inline_and_native_mode(tmp_path: Path) -> None:
    app, ep = _setup_app(tmp_path / "lib", {"util.py": "VAL = 7\n"}, _UTIL_EP)
    ep_rel = ep.relative_to(app).as_posix()

    report = bundle_python_lib(app)
    assert (report.python_lib_present, report.entrypoints) == (True, (ep_rel,))
    assert report.bundled_bytes[ep_rel] > 0
    assert (app / "pythonEnvFiles/pythonEnvFiles.yaml").is_file()
    assert (app / "pythonEnvFiles/content/python_lib/util.py").is_file()
    assert _CLS in ep.read_text("utf-8")

    nr = bundle_python_lib(app, native_python_env=True)
    assert (nr.python_lib_present, nr.native_python_env) == (True, True)
    assert nr.bundled_bytes == {ep_rel: 0}
    assert ep.read_text("utf-8") == _UTIL_EP
    assert (app / "pythonEnvFiles/pythonEnvFiles.yaml").is_file()


def test_bundle_python_lib_relative_app_dir_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, ep = _setup_app(tmp_path / "lib", {"util.py": "VAL = 7\n"}, _UTIL_EP)
    ep_rel = ep.relative_to(app).as_posix()

    monkeypatch.chdir(tmp_path)
    rel_app = Path("lib")
    rel_report = bundle_python_lib(rel_app)
    assert rel_report.entrypoints == (ep_rel,)
    assert rel_report.bundled_bytes[ep_rel] > 0


def test_bundle_python_lib_native_mode_and_error_reporting(
    tmp_path: Path,
) -> None:
    app, ep = _setup_app(tmp_path / "lib", {"util.py": "VAL = 7\n"}, _UTIL_EP)
    ep_rel = ep.relative_to(app).as_posix()
    bundle_python_lib(app)

    assert bundle_python_lib(app, native_python_env=True).to_dict() == {
        "present": True,
        "native_python_env": True,
        "entrypoints": {ep_rel: 0},
    }
    assert _S not in ep.read_text("utf-8")

    (app / "python_lib/util.py").write_text("def broken(:\n", "utf-8")
    with pytest.raises(PythonBundlerError):
        bundle_python_lib(app)


def test_ces_function_parser_constraints(tmp_path: Path) -> None:
    ep_rel = "agents/a/a_callbacks/before_model_callbacks/python_code.py"
    app_dir = _write_app(
        tmp_path / "app",
        {
            "python_lib/guards.py": "def helper(): pass\n",
            ep_rel: "import python_lib.guards\ndef before_model_callback(a: int) -> int: return 1\n",
        },
    )
    bundle_python_lib(app_dir)
    content = (app_dir / ep_rel).read_text("utf-8")
    first_func = next(
        n
        for n in ast.iter_child_nodes(ast.parse(content))
        if isinstance(n, ast.FunctionDef)
    )
    assert first_func.name == "before_model_callback"
    assert "__file__" not in content


def _assert_unique_valid_env_ids(ids: list[str]) -> None:
    assert len(ids) == len(set(ids))
    assert all(5 <= len(item) <= 36 for item in ids)


def test_native_python_env_collision_safe_ids_pruning_and_custom_preservation(
    tmp_path: Path,
) -> None:
    seg = "python_lib/very_long_shared_namespace_segment"
    seed_yaml = "pythonEnvFiles:\n- name: python-lib-helper\n  filePath: content/custom.py\n  description: keep-me\n- name: stale-old-helper\n  filePath: content/python_lib/deleted.py\n"
    app_dir = _write_app(
        tmp_path / "app",
        {
            **{f"{seg}/module_variant_{i}.py": f"V = {i}\n" for i in range(4)},
            "python_lib/helper.py": "X = 1\n",
            "python_lib/old.py": "O = 2\n",
            "pythonEnvFiles/content/custom.py": "C = 2\n",
            "pythonEnvFiles/pythonEnvFiles.yaml": seed_yaml,
        },
    )
    orig = "import python_lib.very_long_shared_namespace_segment.module_variant_0\ndef cb(): return 0\n"
    cb = _make_entrypoint(app_dir, "cb1", orig)

    bundle_python_lib(app_dir, native_python_env=True)
    (app_dir / "python_lib/old.py").unlink()
    bundle_python_lib(app_dir, native_python_env=True)

    cb_text = cb.read_text("utf-8")
    assert cb_text == orig
    assert _S not in cb_text
    assert not (app_dir / "pythonEnvFiles/content/python_lib/old.py").exists()

    manifest = app_dir / "pythonEnvFiles/pythonEnvFiles.yaml"
    entries = yaml.safe_load(manifest.read_text("utf-8"))["pythonEnvFiles"]
    by_path = {e["filePath"]: e for e in entries}
    stale = {"content/python_lib/old.py", "content/python_lib/deleted.py"}
    assert stale.isdisjoint(by_path)
    assert by_path["content/custom.py"] == {
        "name": "python-lib-helper",
        "filePath": "content/custom.py",
        "description": "keep-me",
    }
    assert (
        by_path["content/python_lib/helper.py"]["name"] != "python-lib-helper"
    )
    _assert_unique_valid_env_ids([e["name"] for e in entries])


def test_entrypoint_discovery_layouts(tmp_path: Path) -> None:
    src = "import python_lib.util\ndef before_model_callback(c, r): return python_lib.util.X\n"
    rels = [
        "agents/root_agent/before_model_callbacks_01/python_code.py",
        "agents/a/callbacks/before_model_callbacks/python_code.py",
        "agents/a/a_callbacks/before_model_callbacks/cb1/python_code.py",
        "tools/t1/python_function/python_code.py",
    ]
    app_dir = _write_app(
        tmp_path / "app",
        {"python_lib/util.py": "X = 1\n", **{rel: src for rel in rels}},
    )
    bundle_python_lib(app_dir)
    for rel in rels:
        assert _CLS in (app_dir / rel).read_text("utf-8")


@pytest.mark.usefixtures("isolated_python_lib")
def test_preserves_shebang_coding_docstring_and_semicolon_future(
    tmp_path: Path,
) -> None:
    app_dir = _write_app(
        tmp_path / "app", {"python_lib/helper.py": b"\xef\xbb\xbfVAL = 9\n"}
    )
    ep_shebang = _make_entrypoint(
        app_dir,
        "cb_shebang",
        '#!/usr/bin/env python3\n# -*- coding: utf-8 -*-\n"""Callback docstring."""\nfrom __future__ import annotations\nimport python_lib.helper\ndef run() -> int: return python_lib.helper.VAL\n',
    )
    ep_semi = _make_entrypoint(
        app_dir,
        "cb_semi",
        b"\xef\xbb\xbffrom __future__ import annotations; import python_lib.helper\ndef run() -> int: return python_lib.helper.VAL\n",
    )
    bundle_python_lib(app_dir)

    text_sh = ep_shebang.read_text("utf-8")
    hdr = ["#!/usr/bin/env python3", "# -*- coding: utf-8 -*-"]
    assert text_sh.splitlines()[:2] == hdr
    assert ast.get_docstring(ast.parse(text_sh)) == "Callback docstring."

    semi_bytes = ep_semi.read_bytes()
    shutil.rmtree(app_dir / "python_lib")
    assert _exec_isolated(semi_bytes)["run"]() == 9


@pytest.mark.usefixtures("isolated_python_lib")
def test_preserves_crlf_idempotency_and_native_roundtrip(
    tmp_path: Path,
) -> None:
    orig_crlf = b'from __future__ import annotations\r\nimport python_lib.helper\r\nLEGAL = """Paragraph 1\r\n\r\n\r\nParagraph 2"""\r\ndef run() -> tuple[int, str]:\r\n    return (python_lib.helper.VAL, LEGAL)\r\n'
    app_dir, ep_crlf = _setup_app(
        tmp_path / "app",
        {"helper.py": b"\xef\xbb\xbfVAL = 9\n"},
        orig_crlf,
        "cb_crlf",
    )
    bundle_python_lib(app_dir)

    bundled_crlf = ep_crlf.read_bytes()
    assert b"\r\n" in bundled_crlf
    assert b"return (python_lib.helper.VAL, LEGAL)\r\n" in bundled_crlf
    bundle_python_lib(app_dir)
    assert ep_crlf.read_bytes() == bundled_crlf
    insp = inspect_shared_bundle(bundled_crlf.decode("utf-8"), ep_crlf)
    assert insp.error is None

    bundle_python_lib(app_dir, native_python_env=True)
    assert ep_crlf.read_bytes() == orig_crlf

    shutil.rmtree(app_dir / "python_lib")
    res = _exec_isolated(bundled_crlf)["run"]()
    assert res == (9, "Paragraph 1\n\n\nParagraph 2")


@pytest.mark.parametrize(
    "sep",
    ["\f", "\u2028", "\x85"],
    ids=["form_feed", "line_separator_u2028", "next_line_x85"],
)
def test_unicode_line_separators_do_not_skew_ast_slicing(
    tmp_path: Path, sep: str
) -> None:
    orig = f'"""Docstring with {sep} separator."""\nfrom __future__ import annotations\nimport python_lib.helper\ndef run() -> int: return python_lib.helper.VAL\n'
    app_dir, ep = _setup_app(
        tmp_path / "app", {"helper.py": "VAL = 42\n"}, orig
    )
    bundle_python_lib(app_dir)
    bundled = ep.read_text("utf-8")
    ast.parse(bundled)
    insp = inspect_shared_bundle(bundled, ep)
    assert insp.has_bundle
    assert insp.error is None

    bundle_python_lib(app_dir, native_python_env=True)
    assert ep.read_text("utf-8") == orig


@pytest.mark.usefixtures("isolated_python_lib")
@pytest.mark.parametrize(
    ("name", "module_src"), TRICKY_SOURCES.items(), ids=TRICKY_SOURCES.keys()
)
def test_tricky_module_sources_bundle_inspect_and_exec(
    tmp_path: Path,
    name: str,
    module_src: str,
) -> None:
    app_dir, ep = _setup_app(
        tmp_path / name,
        {"__init__.py": '"""Shared lib."""\n', "tricky.py": module_src},
        ENTRYPOINT_SRC,
        "cb_01",
    )
    expected_ns = _exec_isolated(module_src)
    bundle_python_lib(app_dir)
    bundled = ep.read_text("utf-8")
    insp = inspect_shared_bundle(bundled, ep)
    assert insp.has_bundle
    assert insp.error is None
    assert insp.bundled_modules == {"python_lib", "python_lib.tricky"}

    shutil.rmtree(app_dir / "python_lib")
    scope = _exec_isolated(bundled)
    if "VALUE" in expected_ns:
        assert (
            scope["before_model_callback"](None, None) == expected_ns["VALUE"]
        )


@pytest.mark.usefixtures("isolated_python_lib")
def test_isolated_exec_future_relative_transitive_and_aliased(
    tmp_path: Path,
) -> None:
    ep_rel = "tools/calc/python_function/python_code.py"
    app_dir = _write_app(
        tmp_path / "app",
        {
            "python_lib/__init__.py": "",
            "python_lib/sub/__init__.py": "",
            "python_lib/base.py": f"{_FUT}BASE: int = 3\n",
            "python_lib/sub/mod.py": f"{_FUT}from .. import base\ndef fn(x: int) -> int: return x * base.BASE\n",
            "python_lib/c.py": f"{_FUT}from .sub.mod import fn\ndef c_fn(x: int) -> int: return fn(x) + 1\n",
            "python_lib/b.py": "from . import c\ndef b_fn(x: int) -> int: return c.c_fn(x) + 10\n",
            "python_lib/a.py": "from python_lib.b import b_fn as bf\ndef f(x: int) -> int: return bf(x) + 100\n",
            ep_rel: f'"""Tool docstring."""\n{_FUT}import python_lib.a as a_mod\nfrom python_lib.a import f as g\ndef run() -> int: return a_mod.f(5) + g(5)\n',
        },
    )
    bundle_python_lib(app_dir)
    bundled = (app_dir / ep_rel).read_text("utf-8")
    assert bundled.index(_FUT.strip()) < bundled.index(_CLS)

    shutil.rmtree(app_dir / "python_lib")
    res = _exec_isolated(bundled)["run"]()
    assert res == 2 * ((5 * 3 + 1) + 10 + 100)


@pytest.mark.usefixtures("isolated_python_lib")
def test_from_package_relative_reexport_and_circular_imports(
    tmp_path: Path,
) -> None:
    bundled = _bundle_isolated_src(
        tmp_path / "app",
        {
            "__init__.py": "",
            "a_caller.py": "from python_lib.pkg.helper import FOO\nRESULT = FOO\n",
            "pkg/__init__.py": "from .helper import FOO\nfrom . import sibling\nBAR = FOO + 1\n",
            "pkg/helper.py": "FOO = 41\n",
            "pkg/sibling.py": "S = 's'\n",
            "cyc_a.py": "import python_lib.cyc_b\nVAL_A = 10\ndef fa(): return python_lib.cyc_b.VAL_B + 1\n",
            "cyc_b.py": "import python_lib.cyc_a\nVAL_B = 41\ndef fb(): return python_lib.cyc_a.VAL_A + 2\n",
        },
        "from python_lib import a_caller, pkg\nimport python_lib.cyc_a\ndef run(): return (a_caller.RESULT, pkg.BAR, pkg.sibling.S, python_lib.cyc_a.fa(), python_lib.cyc_a.python_lib.cyc_b.fb())\n",
    )
    res = _exec_isolated(bundled)["run"]()
    assert res == (41, 42, "s", 42, 12)


@pytest.mark.usefixtures("isolated_python_lib")
def test_type_checking_only_and_lazy_imports(tmp_path: Path) -> None:
    app_dir = _write_app(
        tmp_path / "app",
        {
            "python_lib/types_only.py": "import nonexistent_typing_only_dep\nclass MyType: pass\n",
            "python_lib/failing.py": 'raise RuntimeError("boom")\n',
            "python_lib/ok.py": "VALUE = 7\n",
        },
    )
    ep_tc = _make_entrypoint(
        app_dir,
        "cb_tc",
        f"{_FUT}from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    from python_lib.types_only import MyType\ndef run(x: MyType | None = None) -> str: return 'ok'\n",
    )
    ep_lazy = _make_entrypoint(
        app_dir,
        "cb_lazy",
        "def tool(flag: bool) -> int:\n    if flag:\n        from python_lib.failing import x\n        return x\n    import python_lib.ok\n    return python_lib.ok.VALUE\n",
    )
    bundle_python_lib(app_dir)
    assert _S not in ep_tc.read_text("utf-8")
    shutil.rmtree(app_dir / "python_lib")

    res_tc = _exec_isolated(ep_tc.read_text("utf-8"))["run"]()
    assert res_tc == "ok"
    ns_lazy = _exec_isolated(ep_lazy.read_text("utf-8"))
    assert {"python_lib.failing", "python_lib.ok"}.isdisjoint(sys.modules)
    assert ns_lazy["tool"](False) == 7
    with pytest.raises(RuntimeError, match="boom"):
        ns_lazy["tool"](True)
    assert "python_lib.failing" not in sys.modules


def test_bundled_modules_expose_dunder_file_in_isolated_subprocess(
    tmp_path: Path,
) -> None:
    ep_check = (
        "import python_lib.helper as helper, python_lib.pkg as pkg, python_lib.ns as ns, python_lib.ns.leaf as leaf\n"
        "assert helper.STEM == 'helper' and helper.FILE == 'python_lib/helper.py' and helper.__file__ == 'python_lib/helper.py' and helper.__spec__.has_location is True\n"
        "assert pkg.PKG_STEM == '__init__' and pkg.PKG_FILE == 'python_lib/pkg/__init__.py' and pkg.__file__ == 'python_lib/pkg/__init__.py' and pkg.__spec__.has_location is True\n"
        "assert leaf.LEAF_STEM == 'leaf' and leaf.__file__ == 'python_lib/ns/leaf.py' and leaf.__spec__.has_location is True\n"
        "assert ns.__spec__.origin is None and ns.__spec__.has_location is False and not hasattr(ns, '__file__')\nprint('OK')\n"
    )
    bundled = _bundle_isolated_src(
        tmp_path / "app_file",
        {
            "helper.py": "from pathlib import Path\nSTEM, FILE = Path(__file__).stem, __file__\n",
            "pkg/__init__.py": "from pathlib import Path\nPKG_STEM, PKG_FILE = Path(__file__).stem, __file__\n",
            "ns/leaf.py": "from pathlib import Path\nLEAF_STEM = Path(__file__).stem\n",
        },
        ep_check,
    )
    empty_cwd = _write_app(tmp_path / "isolated_empty", {"run_ep.py": bundled})
    assert _run_isolated_py(empty_cwd / "run_ep.py", cwd=empty_cwd) == "OK"


def _bundle_boom_app(tmp_path: Path) -> tuple[str, str]:
    boom_src = 'def fail() -> None:\n    raise ValueError("BUNDLED_LINE")\n'
    bundled = _bundle_isolated_src(
        tmp_path / "app_trace",
        {"boom.py": boom_src},
        "import python_lib.boom\ndef run() -> None: python_lib.boom.fail()\n",
    )
    return boom_src, bundled


@pytest.mark.usefixtures("isolated_python_lib")
def test_loader_implements_inspect_loader_protocol(tmp_path: Path) -> None:
    boom_src, bundled = _bundle_boom_app(tmp_path)
    _exec_isolated(bundled)
    finder = next(
        f for f in sys.meta_path if getattr(f, "_cxas_meta_finder", False)
    )
    assert isinstance(finder, importlib.abc.MetaPathFinder)
    assert isinstance(finder, importlib.abc.InspectLoader)
    assert finder.get_source("python_lib.boom") == boom_src
    assert finder.get_source("python_lib") == ""
    assert finder.is_package("python_lib")
    assert not finder.is_package("python_lib.boom")
    with pytest.raises(ImportError):
        finder.get_source("python_lib.unknown")
    with pytest.raises(ImportError):
        finder.is_package("python_lib.unknown")


@pytest.mark.usefixtures("isolated_python_lib")
def test_loader_inspect_source_and_tracebacks_ignore_stale_disk_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bundled source must win over a stale disk file at cwd/python_lib/*.py."""
    boom_src, bundled = _bundle_boom_app(tmp_path)
    stale_src = 'def fail() -> None:\n    raise ValueError("STALE_DISK_LINE")\n'
    stale_cwd = _write_app(
        tmp_path / "stale", {"python_lib/boom.py": stale_src}
    )
    monkeypatch.chdir(stale_cwd)
    linecache.cache.pop("python_lib/boom.py", None)
    ns = _exec_isolated(bundled)

    boom_mod = sys.modules["python_lib.boom"]
    assert boom_mod.__file__ == "python_lib/boom.py"
    assert boom_mod.__spec__ is not None
    assert boom_mod.__spec__.has_location

    linecache.checkcache()
    assert inspect.getsource(boom_mod) == boom_src
    assert "BUNDLED_LINE" in inspect.getsource(boom_mod.fail)
    assert "STALE_DISK_LINE" not in inspect.getsource(boom_mod)

    with pytest.raises(ValueError, match="BUNDLED_LINE") as exc_info:
        ns["run"]()
    formatted = "".join(traceback.format_exception(exc_info.value))
    assert "BUNDLED_LINE" in formatted
    assert "STALE_DISK_LINE" not in formatted


@pytest.mark.usefixtures("isolated_python_lib")
def test_loader_direct_import_is_noop() -> None:
    before = list(sys.meta_path)
    mod = importlib.import_module("cxas_scrapi.core.python_bundler._loader")
    importlib.reload(mod)
    assert list(sys.meta_path) == before
    assert mod._CXAS_SHARED_BUNDLE.MODULES == ()
    assert {"_Finder", "_install", "_abc"}.isdisjoint(
        dir(mod._CXAS_SHARED_BUNDLE)
    )


@pytest.mark.usefixtures("isolated_python_lib")
def test_pooled_sandbox_two_digests_stale_attrs_and_lazy_merge(
    tmp_path: Path,
) -> None:
    src1 = _bundle_isolated_src(
        tmp_path / "app1",
        {
            "__init__.py": "PKG_SECRET_A = 'pkg-a'\n",
            "cfg.py": "VAL = 1\nTENANT_A_SECRET = 'sec-a'\n",
            "lazy_only.py": "LAZY = 'ok'\n",
        },
        "import python_lib.cfg\ndef run():\n    import python_lib.lazy_only\n    return (python_lib.cfg.VAL, getattr(python_lib.cfg, 'TENANT_A_SECRET', None), getattr(python_lib, 'PKG_SECRET_A', None), python_lib.lazy_only.LAZY)\n",
    )
    src2 = _bundle_isolated_src(
        tmp_path / "app2",
        {"__init__.py": "BRAND = 'B'\n", "cfg.py": "VAL = 2\n"},
        "import python_lib.cfg\ndef run(): return (python_lib.cfg.VAL, getattr(python_lib.cfg, 'TENANT_A_SECRET', None), getattr(python_lib, 'PKG_SECRET_A', None))\n",
    )
    ns1 = _exec_isolated(src1)
    ns2 = _exec_isolated(src2)
    finders = [
        f for f in sys.meta_path if getattr(f, "_cxas_meta_finder", False)
    ]
    assert len(finders) == 1
    assert ns2["run"]() == (2, None, None)
    assert ns1["run"]() == (2, None, None, "ok")


@pytest.mark.usefixtures("isolated_python_lib")
def test_pooled_sandbox_package_leaf_and_namespace_transitions(
    tmp_path: Path,
) -> None:
    src_pkg = _bundle_isolated_src(
        tmp_path / "pkg",
        {"foo/__init__.py": 'X = 1\nPKG = "yes"\n', "foo/bar.py": "BAR = 9\n"},
        "import python_lib.foo\nimport python_lib.foo.bar\ndef run(): return (python_lib.foo.X, python_lib.foo.bar.BAR)\n",
    )
    src_leaf = _bundle_isolated_src(
        tmp_path / "leaf",
        {"foo.py": "X = 1\n"},
        "import python_lib.foo as foo\ndef run(): return (foo.X, hasattr(foo, '__path__'), hasattr(foo, 'bar'), getattr(foo, 'PKG', None))\n",
    )
    src_ns = _bundle_isolated_src(
        tmp_path / "ns",
        {"foo/sub.py": "SUB = 77\n"},
        "import python_lib.foo as foo\nimport python_lib.foo.sub as sub\ndef run(): return (sub.SUB, hasattr(foo, '__path__'), foo.__spec__.origin, getattr(foo, 'PKG', None), hasattr(foo, '__file__'))\n",
    )

    for src, expected in (
        (src_pkg, (1, 9)),
        (src_leaf, (1, False, False, None)),
        (src_ns, (77, True, None, None, False)),
        (src_pkg, (1, 9)),
        (src_ns, (77, True, None, None, False)),
    ):
        assert _exec_isolated(src)["run"]() == expected


@pytest.mark.usefixtures("isolated_python_lib")
def test_pooled_sandbox_warm_reload_transitive_and_circular_invalidation(
    tmp_path: Path,
) -> None:
    def _build_chain(root: Path, val: int) -> str:
        return _bundle_isolated_src(
            root,
            {
                "base.py": f"VALUE = {val}\n",
                "mid.py": "from .base import VALUE\n",
                "top.py": "from .mid import VALUE\n",
                "other.py": "OTHER = 42\n",
                "cyc_a.py": f"SEED = {val}\nfrom . import cyc_b\ndef read(): return (SEED, cyc_b.COPY)\n",
                "cyc_b.py": "from . import cyc_a\nCOPY = cyc_a.SEED\n",
            },
            "from python_lib import base, cyc_a, other, top\n"
            "def run(): return (base.VALUE, top.VALUE, other.OTHER, cyc_a.read())\n",
        )

    ns1 = _exec_isolated(_build_chain(tmp_path / "v1", 1))
    assert ns1["run"]() == (1, 1, 42, (1, 1))
    old_other = sys.modules["python_lib.other"]

    ns2 = _exec_isolated(_build_chain(tmp_path / "v2", 2))
    assert ns2["run"]() == (2, 2, 42, (2, 2))
    assert sys.modules["python_lib.other"] is old_other


def test_direct_and_nested_namespace_packages_bundle_and_execute(
    tmp_path: Path, isolated_python_lib: Callable[[], None]
) -> None:
    app = _write_app(
        tmp_path / "app_ns", {"python_lib/ns/unused.py": "U = 1\n"}
    )
    ep_root = _make_entrypoint(
        app,
        "cb_root",
        "import python_lib\ndef run(): return (hasattr(python_lib, '__path__'), python_lib.__spec__.origin)\n",
    )
    ep_sub = _make_entrypoint(
        app,
        "cb_sub",
        "from python_lib import ns\ndef run(): return (hasattr(ns, '__path__'), ns.__spec__.origin)\n",
    )
    results = bundle_python_lib(app).bundled_bytes
    assert results[ep_root.relative_to(app).as_posix()] > 0
    assert results[ep_sub.relative_to(app).as_posix()] > 0

    src_root = ep_root.read_text("utf-8")
    src_sub = ep_sub.read_text("utf-8")
    assert "    MODULES = ()\n" in src_root
    assert "    NAMESPACES = ('python_lib',)\n" in src_root

    insp_sub = inspect_shared_bundle(src_sub, ep_sub)
    assert insp_sub.error is None
    assert {"python_lib", "python_lib.ns"} <= insp_sub.ancestor_packages

    shutil.rmtree(app / "python_lib")
    for src in (src_root, src_sub):
        isolated_python_lib()
        assert _exec_isolated(src)["run"]() == (True, None)


@pytest.mark.usefixtures("isolated_python_lib")
def test_explicit_root_init_with_namespace_subpackage(tmp_path: Path) -> None:
    app, ep_mix = _setup_app(
        tmp_path / "app_mixed",
        {"__init__.py": 'ROOT_TAG = "explicit"\n', "ns/unused.py": "U = 1\n"},
        "import python_lib.ns\n"
        "def run(): return (python_lib.ROOT_TAG, hasattr(python_lib.ns, '__path__'), python_lib.ns.__spec__.origin)\n",
        "cb_mix",
    )
    bundle_python_lib(app)
    src_mix = ep_mix.read_text("utf-8")
    insp_mix = inspect_shared_bundle(src_mix, ep_mix)
    assert insp_mix.error is None
    assert insp_mix.bundled_modules == frozenset({"python_lib"})
    assert {"python_lib", "python_lib.ns"} <= insp_mix.ancestor_packages

    shutil.rmtree(app / "python_lib")
    assert _exec_isolated(src_mix)["run"]() == ("explicit", True, None)


_TAMPER_CASES: dict[str, tuple[str, str, str]] = {
    "tampered_source": ("r", '"a": "x"', '"a": "HACKED"'),
    "tampered_per_module_digest": (
        "s",
        r"('python_lib/tricky\.py', ')[0-9a-f]{64}'",
        r"\g<1>" + "0" * 64 + "'",
    ),
    "header_comment": ("r", "    MODULES = (", "    # hotfix\n    MODULES = ("),
    "loader_comment": ("r", _DEL, f"    # hotfix\n{_DEL}"),
    "loader_injected_stmt": ("r", _DEL, f"    HOTFIX = 1\n{_DEL}"),
    "loader_missing_del": ("r", f"{_DEL}\n", ""),
    "loader_wrong_compile_mode": (
        "r",
        'compile(src, fn, "exec", dont_inherit=True)',
        'compile(src, fn, "eval", dont_inherit=True)',
    ),
    "class_base": ("r", _CLS, f"class {_S}(object):"),
    "class_decorator": ("r", _CLS, f"@staticmethod\n{_CLS}"),
    "short_digest": ("s", r'(    DIGEST = "[0-9a-f]{16})[0-9a-f]{48}"', r'\1"'),
    "mismatched_is_pkg": (
        "r",
        "('python_lib.tricky', False,",
        "('python_lib.tricky', True,",
    ),
    "duplicate_module_entry": (
        "s",
        r"(        \('python_lib\.tricky',[^\n]+\n)",
        r"\1\1",
    ),
    "leading_slash_filename": ("r", "'python_lib/tricky.py'", "'/tmp/evil.py'"),
    "duplicate_bundle_class": ("d", "", ""),
    "stray_sentinel_ref": ("a", f'\n{_S} = "x"\n', ""),
    "unparsable_block": ("r", "    NAMESPACES = ()", "    NAMESPACES = (("),
}


def _apply_tamper(bundled: str, kind: str, a: str, b: str) -> str:
    match kind:
        case "r":
            return bundled.replace(a, b, 1)
        case "s":
            return re.sub(a, b, bundled, count=1)
        case "d":
            return _extract_bundle_block(bundled) + bundled
        case _:
            return bundled + a


@pytest.mark.parametrize(
    ("kind", "a", "b"), _TAMPER_CASES.values(), ids=_TAMPER_CASES.keys()
)
def test_tampered_bundles_rejected_by_inspect_and_rebundle(
    tmp_path: Path, kind: str, a: str, b: str
) -> None:
    app_dir, ep = _setup_app(
        tmp_path / "app",
        {
            "__init__.py": '"""Shared lib."""\n',
            "tricky.py": TRICKY_SOURCES["comma_quote_dict_and_call"],
        },
        ENTRYPOINT_SRC,
        "cb_01",
    )
    bundle_python_lib(app_dir)
    bundled = ep.read_text("utf-8")
    tampered = _apply_tamper(bundled, kind, a, b)
    assert tampered != bundled

    insp = inspect_shared_bundle(tampered, ep)
    assert insp.has_bundle
    assert insp.error is not None

    ep.write_text(tampered, "utf-8")
    with pytest.raises(BundleDigestMismatchError):
        bundle_python_lib(app_dir)
    assert ep.read_text("utf-8") == tampered


def test_swapped_digest_and_tampered_namespaces_rejected(
    tmp_path: Path,
) -> None:
    app_dir = _write_app(
        tmp_path / "app",
        {"python_lib/mod_a.py": "A = 1\n", "python_lib/mod_b.py": "B = 2\n"},
    )
    ep_a = _make_entrypoint(app_dir, "cb_a", "import python_lib.mod_a\n")
    ep_b = _make_entrypoint(app_dir, "cb_b", "import python_lib.mod_b\n")
    bundle_python_lib(app_dir)

    text_a, text_b = ep_a.read_text("utf-8"), ep_b.read_text("utf-8")
    swapped = text_a.replace(text_a.splitlines()[1], text_b.splitlines()[1], 1)
    assert inspect_shared_bundle(swapped, ep_a).error is not None

    ep_ns = _make_entrypoint(app_dir, "cb_ns", "import python_lib\n")
    bundle_python_lib(app_dir)
    ns_src = ep_ns.read_text("utf-8")
    bad_ns_list = (
        "('os',)",
        "('python_lib..evil',)",
        "('python_lib/ns',)",
        "['python_lib']",
        "(123,)",
        "('python_lib', 'python_lib')",
        "()",
    )
    for bad_ns in bad_ns_list:
        mutated = ns_src.replace("('python_lib',)", bad_ns, 1)
        assert inspect_shared_bundle(mutated, ep_ns).error is not None

    colliding = text_a.replace(
        "    NAMESPACES = ()\n", "    NAMESPACES = ('python_lib.mod_a',)\n", 1
    )
    assert inspect_shared_bundle(colliding, ep_a).error is not None


def test_bundle_size_64kib_exact_boundary(tmp_path: Path) -> None:
    assert MAX_BUNDLE_BYTES_PER_FILE == 64 * 1024
    app_dir, cb = _setup_app(
        tmp_path / "b64",
        {"big.py": "X = ''\n"},
        "import python_lib.big\n",
        "cb1",
    )
    cb_rel = cb.relative_to(app_dir).as_posix()
    pad = (
        MAX_BUNDLE_BYTES_PER_FILE
        - bundle_python_lib(app_dir).bundled_bytes[cb_rel]
    )
    assert pad > 0

    (app_dir / "python_lib/big.py").write_text(f"X = '{'a' * pad}'\n", "utf-8")
    assert (
        bundle_python_lib(app_dir).bundled_bytes[cb_rel]
        == MAX_BUNDLE_BYTES_PER_FILE
    )

    (app_dir / "python_lib/big.py").write_text(
        f"X = '{'a' * (pad + 1)}'\n", "utf-8"
    )
    with pytest.raises(BundleSizeError):
        bundle_python_lib(app_dir)


@pytest.mark.parametrize(
    "bad_src",
    ["def broken(:\n    pass\n", "return 1\n", "X = '\x00'\n"],
    ids=["syntax_error", "top_level_return", "null_byte"],
)
def test_invalid_shared_module_syntax_rejected(
    tmp_path: Path, bad_src: str
) -> None:
    app, ep = _setup_app(
        tmp_path / "syn", {"bad.py": bad_src}, "import python_lib.bad\n", "cb1"
    )
    with pytest.raises(PythonBundlerError, match="not valid Python"):
        bundle_python_lib(app)
    assert ep.read_text("utf-8") == "import python_lib.bad\n"


def test_invalid_entrypoint_and_non_utf8_rejected(tmp_path: Path) -> None:
    app_ep, _ = _setup_app(
        tmp_path / "ep_bad",
        {"ok.py": "X = 1\n"},
        "import python_lib.ok\nreturn 1\n",
        "cb1",
    )
    for native in (False, True):
        with pytest.raises(PythonBundlerError, match="not valid Python"):
            bundle_python_lib(app_ep, native_python_env=native)

    app_enc, _ = _setup_app(
        tmp_path / "enc_bad",
        {"raw.py": b"\xff\xfe\x00invalid\n"},
        "import python_lib.raw\n",
        "cb1",
    )
    with pytest.raises(PythonBundlerError, match="not valid UTF-8"):
        bundle_python_lib(app_enc)


def test_symlink_in_python_lib_and_entrypoint_rejected(tmp_path: Path) -> None:
    secret = tmp_path / "outside_secret.py"
    secret.write_text("SECRET = 'LEAK'\n", "utf-8")

    app_sym = tmp_path / "sym"
    (app_sym / "python_lib").mkdir(parents=True)
    os.symlink(secret, app_sym / "python_lib/leak.py")
    _make_entrypoint(app_sym, "cb1", "import python_lib.leak\n")
    with pytest.raises(PythonBundlerError):
        bundle_python_lib(app_sym)

    app_ep_sym, ep_link = _setup_app(
        tmp_path / "ep_sym", {"u.py": "X = 1\n"}, "import python_lib.u\n", "cb1"
    )
    ep_link.unlink()
    os.symlink(secret, ep_link)
    with pytest.raises(PythonBundlerError):
        bundle_python_lib(app_ep_sym)
    assert secret.read_text("utf-8") == "SECRET = 'LEAK'\n"


_UNRESOLVED_CASES = {
    "missing_relative": (
        {"helper.py": "from .missing import VALUE\n"},
        "import python_lib.helper\ndef run(): return python_lib.helper.VALUE\n",
        r"Unresolved shared Python import 'python_lib\.missing'",
    ),
    "namespace_missing_child": (
        {"ns/helper.py": "from . import missing\n"},
        "import python_lib.ns.helper\n",
        r"Unresolved shared Python import 'python_lib\.ns\.missing'",
    ),
    "relative_escape": (
        {"helper.py": "from ..escaped import X\n"},
        "import python_lib.helper\n",
        r"Unresolved shared Python import '\.\.escaped'",
    ),
    "missing_except_fallback": (
        {"__init__.py": ""},
        "try:\n    import python_lib.optional\nexcept ImportError:\n    import python_lib.missing_fallback\n",
        r"Unresolved shared Python import 'python_lib\.missing_fallback'",
    ),
}


@pytest.mark.parametrize(
    ("plib", "ep_src", "match"),
    _UNRESOLVED_CASES.values(),
    ids=_UNRESOLVED_CASES.keys(),
)
def test_unresolved_python_lib_imports_rejected(
    tmp_path: Path, plib: dict[str, str], ep_src: str, match: str
) -> None:
    app, ep = _setup_app(tmp_path, plib, ep_src)
    with pytest.raises(PythonBundlerError, match=match):
        bundle_python_lib(app)
    assert ep.read_text("utf-8") == ep_src


@pytest.mark.usefixtures("isolated_python_lib")
@pytest.mark.parametrize(
    ("plib", "ep_src", "expected"),
    [
        (
            {
                "base.py": "VALUE = 99\n",
                "helper.py": "from .base import VALUE\n",
            },
            "import python_lib.helper\ndef run(): return python_lib.helper.VALUE\n",
            99,
        ),
        (
            {
                "pkg/__init__.py": "EXPORTED_CONST = 7\n",
                "pkg/helper.py": "from . import EXPORTED_CONST\n",
            },
            "import python_lib.pkg.helper as h\ndef run(): return h.EXPORTED_CONST\n",
            7,
        ),
    ],
    ids=["module_attr", "pkg_init_const"],
)
def test_exported_attributes_from_modules_and_packages_bundle(
    tmp_path: Path, plib: dict[str, str], ep_src: str, expected: int
) -> None:
    app, ep = _setup_app(tmp_path, plib, ep_src)
    assert (
        bundle_python_lib(app).bundled_bytes[ep.relative_to(app).as_posix()] > 0
    )
    shutil.rmtree(app / "python_lib")
    assert _exec_isolated(ep.read_text("utf-8"))["run"]() == expected


def test_optional_try_except_import_error_bundling_and_fallback(
    tmp_path: Path,
) -> None:
    """`try/except ImportError` imports succeed when missing, bundle when present."""
    ep_src = "try:\n    import python_lib.optional as opt\n    VAL1 = opt.VALUE\nexcept ImportError:\n    VAL1 = 'fallback1'\ntry:\n    from python_lib.opt2 import X as VAL2\nexcept ModuleNotFoundError:\n    VAL2 = 'fallback2'\nprint(f'{VAL1}:{VAL2}')\n"
    app_miss = tmp_path / "app_opt_miss"
    (app_miss / "python_lib").mkdir(parents=True)
    ep_miss = _make_entrypoint(app_miss, "cb_opt", ep_src)
    res_miss = bundle_python_lib(app_miss).bundled_bytes
    assert res_miss[ep_miss.relative_to(app_miss).as_posix()] == 0
    shutil.rmtree(app_miss / "python_lib")
    assert _run_isolated_py(ep_miss) == "fallback1:fallback2"

    app_ok, ep_ok = _setup_app(
        tmp_path / "app_opt_present",
        {"optional.py": "VALUE = 'bundled'\n"},
        ep_src,
    )
    assert (
        bundle_python_lib(app_ok).bundled_bytes[
            ep_ok.relative_to(app_ok).as_posix()
        ]
        > 0
    )
    shutil.rmtree(app_ok / "python_lib")
    assert _run_isolated_py(ep_ok) == "bundled:fallback2"


def test_native_python_env_rejects_missing_transitive_and_allows_optional(
    tmp_path: Path,
) -> None:
    """`native_python_env=True` validates required transitive imports too."""
    app_bad, _ = _setup_app(
        tmp_path / "bad",
        {"helper.py": "from .missing import VALUE\n"},
        "import python_lib.helper\n",
    )
    with pytest.raises(
        PythonBundlerError,
        match=r"Unresolved shared Python import 'python_lib\.missing'",
    ):
        bundle_python_lib(app_bad, native_python_env=True)

    opt_helper = "try:\n    from .optional import VALUE\nexcept ImportError:\n    VALUE = 1\n"
    app_opt, ep_opt = _setup_app(
        tmp_path / "opt",
        {"helper.py": opt_helper},
        "import python_lib.helper\n",
    )
    assert bundle_python_lib(app_opt, native_python_env=True).bundled_bytes == {
        ep_opt.relative_to(app_opt).as_posix(): 0
    }
    assert _S not in ep_opt.read_text("utf-8")


@pytest.mark.usefixtures("isolated_python_lib")
def test_pooled_sandbox_evicts_stale_submodules_on_parent_reload(
    tmp_path: Path,
) -> None:
    src_a = _bundle_isolated_src(
        tmp_path / "tenant_a",
        {
            "__init__.py": 'BRAND = "A"\n',
            "secret_a.py": 'from python_lib import BRAND\nLEAK = f"S_{BRAND}"\n',
        },
        "import python_lib.secret_a\n"
        "def run(): return python_lib.secret_a.LEAK\n",
    )
    src_b = _bundle_isolated_src(
        tmp_path / "tenant_b",
        {
            "__init__.py": 'BRAND = "B"\n',
            "util_b.py": "from python_lib import BRAND\nVAL = BRAND\n",
        },
        "import python_lib\nimport python_lib.util_b\n"
        "def run(): return (python_lib.BRAND, hasattr(python_lib, 'secret_a'))\n",
    )
    assert _exec_isolated(src_a)["run"]() == "S_A"
    assert _exec_isolated(src_b)["run"]() == ("B", False)
    assert "python_lib.secret_a" not in sys.modules


@pytest.mark.usefixtures("isolated_python_lib")
def test_pooled_sandbox_evicts_disk_explicit_package_for_namespace_bundle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    disk_root = _write_app(
        tmp_path / "disk_root",
        {"python_lib/__init__.py": 'DISK_MARKER = "from_disk"\n'},
    )
    monkeypatch.syspath_prepend(str(disk_root))
    disk_mod = importlib.import_module("python_lib")
    assert getattr(disk_mod, "DISK_MARKER", None) == "from_disk"

    bundled = _bundle_isolated_src(
        tmp_path / "ns_app",
        {"util.py": "VAL = 7\n"},
        "import python_lib.util\nimport python_lib\n"
        "def run(): return ("
        "python_lib.util.VAL, "
        "getattr(python_lib, 'DISK_MARKER', None), "
        "hasattr(python_lib, '__file__'), "
        "python_lib.__spec__.origin)\n",
    )
    assert _exec_isolated(bundled)["run"]() == (7, None, False, None)


@pytest.mark.parametrize(
    ("name", "target_rel", "body", "link_rel", "check_rel"),
    [
        (
            "sym_ep",
            "victim.py",
            "import python_lib.u\nVICTIM = True\n",
            "agents/a/before_model_callbacks/cb/python_code.py",
            "victim.py",
        ),
        (
            "sym_yaml",
            "app.yaml",
            "displayName: MyApp\n",
            "pythonEnvFiles/pythonEnvFiles.yaml",
            "app.yaml",
        ),
        (
            "sym_dest",
            "agents",
            "KEEP\n",
            "pythonEnvFiles/content/python_lib",
            "agents/keep.txt",
        ),
    ],
    ids=["ep", "yaml", "dest"],
)
def test_confined_symlinks_rejected_for_entrypoint_and_env_files(
    tmp_path: Path,
    name: str,
    target_rel: str,
    body: str,
    link_rel: str,
    check_rel: str,
) -> None:
    app = _write_app(
        tmp_path / name, {"python_lib/u.py": "X = 1\n", check_rel: body}
    )
    link = app / link_rel
    link.parent.mkdir(parents=True, exist_ok=True)
    os.symlink(app / target_rel, link)
    with pytest.raises(PythonBundlerError):
        bundle_python_lib(app)
    assert (app / check_rel).read_text("utf-8") == body


def test_shared_module_package_precedence_over_sibling_file(
    tmp_path: Path,
) -> None:
    bundled = _bundle_isolated_src(
        tmp_path / "pkg_vs_file",
        {"foo/__init__.py": 'SRC = "init"\n', "foo.py": 'SRC = "leaf"\n'},
        "import python_lib.foo as foo\n"
        "print(f'{foo.SRC}:{hasattr(foo, \"__path__\")}:{foo.__file__}')\n",
    )
    script = _write_app(tmp_path / "run_pkg", {"ep.py": bundled}) / "ep.py"
    assert (
        _run_isolated_py(script, cwd=script.parent)
        == "init:True:python_lib/foo/__init__.py"
    )


def test_leaf_module_shadows_namespace_directory_pep420(tmp_path: Path) -> None:
    app, _ = _setup_app(
        tmp_path / "pep420",
        {"foo.py": 'SRC = "leaf"\n', "foo/bar.py": "BAR = 1\n"},
        "import python_lib.foo.bar\n",
    )
    with pytest.raises(PythonBundlerError):
        bundle_python_lib(app)


def test_dotted_python_filename_not_resolved_as_nested_module(
    tmp_path: Path,
) -> None:
    app, _ = _setup_app(
        tmp_path / "dotted",
        {"a.b.py": "VAL = 99\n"},
        "import python_lib.a.b\n",
    )
    with pytest.raises(PythonBundlerError, match="Unresolved"):
        bundle_python_lib(app)


def test_bundle_shared_python_ignores_stale_env_files_when_python_lib_exists(
    tmp_path: Path,
) -> None:
    app = _write_app(
        tmp_path / "stale_env",
        {
            "pythonEnvFiles/content/python_lib/foo/__init__.py": "OLD = 1\n",
            "pythonEnvFiles/content/python_lib/deleted.py": "DEL = 1\n",
            "python_lib/foo.py": "NEW = 2\n",
        },
    )
    ep_del = _make_entrypoint(app, "cb_del", "import python_lib.deleted\n")
    with pytest.raises(PythonBundlerError, match="deleted"):
        bundle_python_lib(app)
    ep_del.unlink()
    ep_foo = _make_entrypoint(
        app,
        "cb_foo",
        "import python_lib.foo as foo\n"
        "print(f'{foo.NEW}:{hasattr(foo, \"__path__\")}:{foo.__file__}')\n",
    )
    bundle_python_lib(app)
    shutil.rmtree(app / "python_lib")
    shutil.rmtree(app / "pythonEnvFiles")
    assert _run_isolated_py(ep_foo) == "2:False:python_lib/foo.py"


def test_synthesize_python_env_files_preserves_yaml12_strings_and_unicode(
    tmp_path: Path,
) -> None:
    app = _write_app(
        tmp_path / "yaml12_env",
        {
            "python_lib/util.py": "X = 1\n",
            "pythonEnvFiles/pythonEnvFiles.yaml": (
                "pythonEnvFiles:\n"
                "- name: on\n"
                "  filePath: content/custom.py\n"
                "  country: NO\n"
                "  label: Café\n"
            ),
        },
    )
    bundle_python_lib(app)
    raw = (app / "pythonEnvFiles/pythonEnvFiles.yaml").read_text("utf-8")
    assert "Café" in raw
    entries = {e["filePath"]: e for e in load_yaml_12(raw)["pythonEnvFiles"]}
    assert entries["content/custom.py"]["name"] == "on"
    assert entries["content/custom.py"]["country"] == "NO"


def test_discover_entrypoints_ignores_hidden_tool_and_callback_dirs(
    tmp_path: Path,
) -> None:
    app = _write_app(
        tmp_path / "hidden_ep",
        {
            "python_lib/u.py": "X = 1\n",
            "tools/.hidden_tool/python_function/python_code.py": "def bad(:\n",
            "agents/a/.hidden_callbacks/cb/python_code.py": "def bad2(:\n",
        },
    )
    ep_ok = _make_entrypoint(app, "cb_ok", "import python_lib.u\n")
    res = bundle_python_lib(app).bundled_bytes
    assert list(res) == [ep_ok.relative_to(app).as_posix()]


_BS_HEADER_CASES = {
    "doc_backslash_semi": '"doc" \\\n; import python_lib.u\nprint(python_lib.u.X)\n',
    "future_backslash_semi": f"{_FUT.rstrip()} \\\n; import python_lib.u\nprint(python_lib.u.X)\n",
    "future_backslash_blank": f"{_FUT.rstrip()} \\\n\nimport python_lib.u\nprint(python_lib.u.X)\n",
    "doc_double_backslash_semi": '"doc" \\\n; \\\nimport python_lib.u\nprint(python_lib.u.X)\n',
}


@pytest.mark.parametrize(
    "ep_src", _BS_HEADER_CASES.values(), ids=_BS_HEADER_CASES.keys()
)
def test_bundle_preserves_backslash_continuation_after_header(
    tmp_path: Path, ep_src: str
) -> None:
    app = _write_app(tmp_path / "bs_hdr", {"python_lib/u.py": "X = 42\n"})
    ep = _make_entrypoint(app, "cb", ep_src)
    bundle_python_lib(app)
    shutil.rmtree(app / "python_lib")
    assert _run_isolated_py(ep) == "42"


@pytest.mark.usefixtures("isolated_python_lib")
def test_loader_handles_none_sentinel_in_sys_modules(tmp_path: Path) -> None:
    app = _write_app(
        tmp_path / "none_mod",
        {"python_lib/a.py": "A = 1\n", "python_lib/b.py": "B = 2\n"},
    )
    ep1 = _make_entrypoint(app, "cb1", "import python_lib.a\n")
    ep2 = _make_entrypoint(
        app, "cb2", "import python_lib.b\nRES = python_lib.b.B\n"
    )
    bundle_python_lib(app)
    _exec_isolated(ep1.read_text("utf-8"))
    sys.modules["python_lib.b"] = None  # type: ignore[assignment]
    assert _exec_isolated(ep2.read_text("utf-8"))["RES"] == 2


@pytest.mark.parametrize("collision", ["dest_lib_file", "manifest_yaml_dir"])
def test_synthesize_env_files_rejects_path_type_collisions(
    tmp_path: Path, collision: str
) -> None:
    app = _write_app(tmp_path / collision, {"python_lib/u.py": "X = 1\n"})
    if collision == "dest_lib_file":
        dest = app / "pythonEnvFiles" / "content" / "python_lib"
        dest.parent.mkdir(parents=True)
        dest.write_text("not a dir", encoding="utf-8")
    else:
        (app / "pythonEnvFiles" / "pythonEnvFiles.yaml").mkdir(parents=True)
    with pytest.raises(PythonBundlerError):
        bundle_python_lib(app)


def test_loader_isolates_future_flags_from_entrypoint(tmp_path: Path) -> None:
    app, ep = _setup_app(
        tmp_path / "future_iso",
        {
            "plain.py": "def fn(x: int) -> str:\n    return str(x)\n",
            "deferred.py": f"{_FUT}def fn(x: int) -> str:\n    return str(x)\n",
        },
        f"{_FUT}"
        "import python_lib.plain as plain\n"
        "import python_lib.deferred as deferred\n"
        'assert plain.fn.__annotations__ == {"x": int, "return": str}\n'
        'assert deferred.fn.__annotations__ == {"x": "int", "return": "str"}\n'
        'print("ok")\n',
    )
    bundle_python_lib(app)
    shutil.rmtree(app / "python_lib")
    assert _run_isolated_py(ep) == "ok"


_BAD_ENV_YAMLS: dict[str, str] = {
    "root_list": "- just_a_list\n",
    "entries_dict": "pythonEnvFiles: {bad: shape}\n",
    "entries_str": "pythonEnvFiles: oops\n",
    "entries_null": "pythonEnvFiles: null\n",
    "extra_top_key": "otherKey: 1\npythonEnvFiles: []\n",
    "non_mapping_entry": "pythonEnvFiles:\n  - not_a_mapping\n",
    "dup_top_key": "pythonEnvFiles: []\npythonEnvFiles: []\n",
    "dup_entry_key": "pythonEnvFiles:\n  - name: a\n    name: b\n    filePath: content/custom.py\n",
    "explicit_map_scalar": '!!map "bad"\n',
    "explicit_map_seq": "!!map [1, 2]\n",
}


@pytest.mark.parametrize(
    "bad_yaml", _BAD_ENV_YAMLS.values(), ids=_BAD_ENV_YAMLS.keys()
)
def test_synthesize_env_files_rejects_malformed_manifest(
    tmp_path: Path, bad_yaml: str
) -> None:
    app = _write_app(
        tmp_path / "bad_env",
        {
            "python_lib/u.py": "X = 1\n",
            "pythonEnvFiles/pythonEnvFiles.yaml": bad_yaml,
            "pythonEnvFiles/content/python_lib/keep.py": "KEEP = 1\n",
        },
    )
    yaml_path = app / "pythonEnvFiles/pythonEnvFiles.yaml"
    keep_path = app / "pythonEnvFiles/content/python_lib/keep.py"
    orig = yaml_path.read_bytes()
    with pytest.raises(PythonBundlerError):
        bundle_python_lib(app)
    assert yaml_path.read_bytes() == orig
    assert keep_path.read_text("utf-8") == "KEEP = 1\n"


_UNCHANGED_ENV_CASES = {
    "matching_entries": (
        {"python_lib/util.py": "X = 1\n"},
        '# keep comment\npythonEnvFiles:\n  - name: "custom"\n    filePath: "content/custom.py"\n  - name: "python-lib-util"\n    filePath: "content/python_lib/util.py"\n',
    ),
    "unsorted_matching_entries": (
        {"python_lib/util.py": "X = 1\n"},
        '# keep order\npythonEnvFiles:\n  - name: "python-lib-util"\n    filePath: "content/python_lib/util.py"\n  - name: "custom"\n    filePath: "content/custom.py"\n',
    ),
    "empty_lib_custom_entries": (
        {},
        '# custom only\npythonEnvFiles:\n  - name: "z"\n    filePath: "content/z.py"\n  - name: "a"\n    filePath: "content/a.py"\n',
    ),
    "empty_comment_only": ({}, "# empty manifest\n"),
}


@pytest.mark.parametrize(
    ("plib", "seed_yaml"),
    _UNCHANGED_ENV_CASES.values(),
    ids=_UNCHANGED_ENV_CASES.keys(),
)
def test_synthesize_env_files_preserves_unchanged_manifest_bytes(
    tmp_path: Path, plib: dict[str, str], seed_yaml: str
) -> None:
    app = _write_app(
        tmp_path / "keep_bytes",
        {**plib, "pythonEnvFiles/pythonEnvFiles.yaml": seed_yaml},
    )
    (app / "python_lib").mkdir(exist_ok=True)
    yaml_path = app / "pythonEnvFiles/pythonEnvFiles.yaml"
    orig = yaml_path.read_bytes()
    bundle_python_lib(app)
    assert yaml_path.read_bytes() == orig


@pytest.mark.parametrize(
    "rel_dir",
    [
        "python_lib/locked_sub",
        "pythonEnvFiles",
        "agents/root_agent/before_model_callbacks/locked_cb",
        "agents/locked_agent",
        "tools/locked_tool",
        "tools/my_tool/python_function",
    ],
)
def test_unreadable_directory_fails_bundler_naming_path(
    tmp_path: Path, rel_dir: str
) -> None:
    if getattr(os, "geteuid", lambda: 0)() == 0:
        pytest.skip("POSIX non-root chmod test")
    needle = Path(rel_dir).name
    app = _write_app(tmp_path / needle, {"python_lib/u.py": "X = 1\n"})
    locked = app / rel_dir
    locked.mkdir(parents=True, exist_ok=True)
    locked.chmod(0o000)
    try:
        with pytest.raises(PythonBundlerError, match=re.escape(needle)):
            bundle_python_lib(app)
    finally:
        locked.chmod(0o755)


def test_unreadable_env_manifest_reports_read_error(tmp_path: Path) -> None:
    if getattr(os, "geteuid", lambda: 0)() == 0:
        pytest.skip("POSIX non-root chmod test")
    app = _write_app(
        tmp_path / "locked_yaml",
        {
            "python_lib/u.py": "X = 1\n",
            "pythonEnvFiles/pythonEnvFiles.yaml": "pythonEnvFiles: []\n",
        },
    )
    manifest = app / "pythonEnvFiles/pythonEnvFiles.yaml"
    manifest.chmod(0o000)
    try:
        with pytest.raises(PythonBundlerError, match="Cannot read"):
            bundle_python_lib(app)
    finally:
        manifest.chmod(0o644)


@pytest.mark.parametrize(
    ("rel_file", "mode"),
    [
        ("python_lib/locked.py", 0o000),
        ("agents/root/before_model_callbacks/cb/python_code.py", 0o000),
        ("tools/t1/python_function/python_code.py", 0o000),
        ("agents/root/before_model_callbacks/cb/python_code.py", 0o444),
    ],
    ids=["plib_000", "cb_000", "tool_000", "cb_444"],
)
def test_unreadable_or_readonly_python_files_raise_bundler_error(
    tmp_path: Path, rel_file: str, mode: int
) -> None:
    if getattr(os, "geteuid", lambda: 0)() == 0:
        pytest.skip("POSIX non-root chmod test")
    app = _write_app(
        tmp_path / "locked_py",
        {
            "python_lib/u.py": "X = 1\n",
            rel_file: "import python_lib.u\nY = python_lib.u.X\n",
        },
    )
    target = app / rel_file
    target.chmod(mode)
    try:
        with pytest.raises(PythonBundlerError, match=re.escape(target.name)):
            bundle_python_lib(app)
    finally:
        target.chmod(0o644)
