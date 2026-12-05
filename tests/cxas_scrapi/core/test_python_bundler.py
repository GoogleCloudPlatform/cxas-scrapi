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

"""Unit tests for the stage-only ``python_lib/`` AST bundler."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from typing import TYPE_CHECKING, Any

import pytest

from cxas_scrapi.core.python_bundler import (
    PythonBundleReport,
    PythonBundlerError,
    bundle_python_lib,
)
from tests.cxas_scrapi.app_fixtures import exec_isolated, write_tree

if TYPE_CHECKING:
    from pathlib import Path

_CB_REL = "agents/root/before_model_callbacks/cb/python_code.py"
_TOOL_REL = "tools/calc/python_function/python_code.py"
_GUARD_REL = "guardrails/safety/callback.py"
_UNRELATED_REL = "agents/root/after_model_callbacks/plain/python_code.py"


def _make_app(
    root: Path,
    *,
    cb_code: str = "import python_lib.a\nRESULT = python_lib.a.VALUE\n",
    extra: dict[str, str | bytes | dict[str, Any]] | None = None,
) -> Path:
    files: dict[str, str | bytes | dict[str, Any]] = {
        "agents/root/root.json": {
            "displayName": "root",
            "beforeModelCallbacks": [{"pythonCode": _CB_REL}],
        },
        _CB_REL: cb_code,
    }
    if extra:
        files.update(extra)
    return write_tree(root, files)


@pytest.mark.usefixtures("isolated_python_lib")
def test_bundles_direct_transitive_relative_packages_and_categories(
    tmp_path: Path,
) -> None:
    app = _make_app(
        tmp_path / "app",
        cb_code=(
            "from python_lib.pkg import sub\n"
            "import python_lib.ns.leaf\n"
            "OUT = (sub.run(), python_lib.ns.leaf.TAG)\n"
        ),
        extra={
            "python_lib/__init__.py": "ROOT = 'root'\n",
            "python_lib/base.py": "BASE = 'base'\n",
            "python_lib/pkg/__init__.py": "PKG = 'pkg'\n",
            "python_lib/pkg/helper.py": (
                "from ..base import BASE\n"
                "from . import PKG\n"
                "def tag(): return f'{PKG}:{BASE}'\n"
            ),
            "python_lib/pkg/sub.py": (
                "from . import helper\n"
                "import python_lib\n"
                "def run(): return f'{python_lib.ROOT}:{helper.tag()}'\n"
            ),
            "python_lib/ns/leaf.py": "TAG = 'ns-leaf'\n",
            "agents/root/root.json": {
                "displayName": "root",
                "beforeModelCallbacks": [
                    {"pythonCode": _CB_REL},
                    {"pythonCode": "def inline_cb(ctx): return None\n"},
                ],
                "afterModelCallbacks": [{"pythonCode": _UNRELATED_REL}],
            },
            _UNRELATED_REL: (
                "from typing import TYPE_CHECKING\n"
                "if TYPE_CHECKING:\n"
                "    import python_lib.does_not_exist\n"
                "PLAIN = 1\n"
            ),
            "tools/calc/calc.yaml": (
                "displayName: calc\n"
                "pythonFunction:\n"
                f"  pythonCode: {_TOOL_REL}\n"
            ),
            _TOOL_REL: "from python_lib.base import BASE\nTOOL_OUT = BASE\n",
            "guardrails/safety/safety.json": {
                "displayName": "safety",
                "codeCallback": {
                    "beforeModelCallback": {"pythonCode": "callback.py"}
                },
            },
            _GUARD_REL: "import python_lib.ns.leaf as lf\nGUARD_OUT = lf.TAG\n",
        },
    )
    unrelated_before = (app / _UNRELATED_REL).read_bytes()

    report = bundle_python_lib(app)
    assert report.python_lib_present
    assert tuple(report.bundled_bytes) == (_CB_REL, _GUARD_REL, _TOOL_REL)
    assert report.to_dict() == {
        "present": True,
        "entrypoints": {
            _CB_REL: (app / _CB_REL).stat().st_size,
            _GUARD_REL: (app / _GUARD_REL).stat().st_size,
            _TOOL_REL: (app / _TOOL_REL).stat().st_size,
        },
    }
    assert (app / _UNRELATED_REL).read_bytes() == unrelated_before

    shutil.rmtree(app / "python_lib")
    assert exec_isolated(app / _CB_REL, "OUT") == "('root:pkg:base', 'ns-leaf')"
    assert exec_isolated(app / _TOOL_REL, "TOOL_OUT") == "base"
    assert exec_isolated(app / _GUARD_REL, "GUARD_OUT") == "ns-leaf"

    ns = {}
    exec(compile((app / _CB_REL).read_text("utf-8"), "cb.py", "exec"), ns)
    assert ns["OUT"] == ("root:pkg:base", "ns-leaf")


@pytest.mark.parametrize(
    ("name", "raw_ep", "expect_crlf", "expect_bom"),
    [
        (
            "bom_shebang_coding_doc_future",
            (
                "\ufeff#!/usr/bin/env python3\n"
                "# -*- coding: utf-8 -*-\n"
                '"""Entrypoint docstring."""\n'
                "from __future__ import annotations  # inline comment\n"
                "import python_lib.typed as typed\n"
                "RES = (typed.ann(), __doc__)\n"
            ),
            False,
            True,
        ),
        (
            "crlf_doc_and_future",
            (
                '"""Doc."""\r\n'
                "from __future__ import annotations\r\n"
                "import python_lib.typed as typed\r\n"
                "RES = (typed.ann(), __doc__)\r\n"
            ),
            True,
            False,
        ),
        (
            "standalone_doc_with_comment",
            (
                '"""Standalone docstring."""  # header comment\n'
                "import python_lib.typed as typed\n"
                "RES = (typed.ann(), __doc__)\n"
            ),
            False,
            False,
        ),
    ],
    ids=[
        "bom_shebang_coding_doc_future",
        "crlf_doc_and_future",
        "standalone_doc_with_comment",
    ],
)
def test_preserves_headers_line_endings_and_isolates_future_annotations(
    tmp_path: Path,
    name: str,
    raw_ep: str,
    expect_crlf: bool,
    expect_bom: bool,
) -> None:
    app = _make_app(
        tmp_path / name,
        cb_code=raw_ep,
        extra={
            "python_lib/typed.py": (
                "def f(x: int) -> str:\n"
                "    return str(x)\n"
                "def ann():\n"
                "    return f.__annotations__['x'] is int\n"
            )
        },
    )
    bundle_python_lib(app)
    staged_bytes = (app / _CB_REL).read_bytes()
    assert staged_bytes.startswith(b"\xef\xbb\xbf") is expect_bom
    if expect_crlf:
        assert b"\r\n" in staged_bytes
        assert b"\n" not in staged_bytes.replace(b"\r\n", b"")

    shutil.rmtree(app / "python_lib")
    out = exec_isolated(app / _CB_REL, "RES[0]")
    assert out == "True"


@pytest.mark.parametrize(
    ("name", "raw_ep"),
    [
        (
            "semicolon_after_future",
            (
                '"""Doc"""; from __future__ import annotations; '
                "import python_lib.typed as typed\r\n"
                "RES = (typed.ann(), __doc__)\r\n"
            ),
        ),
        (
            "backslash_after_future",
            (
                "from __future__ import annotations; \\\n"
                "    import python_lib.typed as typed\n"
                "RES = (typed.ann(), None)\n"
            ),
        ),
        (
            "semicolon_after_docstring",
            (
                '"""Doc"""; import python_lib.typed as typed\n'
                "RES = (typed.ann(), __doc__)\n"
            ),
        ),
    ],
    ids=["semicolon_future", "backslash_future", "semicolon_doc"],
)
def test_rejects_inline_code_after_docstring_or_future_header(
    tmp_path: Path, name: str, raw_ep: str
) -> None:
    app = _make_app(
        tmp_path / name,
        cb_code=raw_ep,
        extra={"python_lib/typed.py": "VALUE = 1\n"},
    )
    with pytest.raises(PythonBundlerError, match="on their own lines"):
        bundle_python_lib(app)


def test_determinism_missing_lib_and_external_lib_dir_untouched(
    tmp_path: Path,
) -> None:
    empty_app = _make_app(tmp_path / "no_lib")
    before = (empty_app / _CB_REL).read_bytes()
    assert bundle_python_lib(empty_app) == PythonBundleReport(
        python_lib_present=False
    )
    assert (empty_app / _CB_REL).read_bytes() == before

    ext_lib = write_tree(tmp_path / "shared_src", {"a.py": "VALUE = 7\n"})
    lib_before = (ext_lib / "a.py").read_bytes()
    app1 = _make_app(tmp_path / "run1")
    app2 = _make_app(tmp_path / "run2")
    r1 = bundle_python_lib(app1, python_lib_dir=ext_lib)
    r2 = bundle_python_lib(app2, python_lib_dir=ext_lib)
    assert r1.to_dict() == r2.to_dict()
    assert (app1 / _CB_REL).read_bytes() == (app2 / _CB_REL).read_bytes()
    assert (ext_lib / "a.py").read_bytes() == lib_before
    assert exec_isolated(app1 / _CB_REL, "RESULT") == "7"


def test_pep420_package_precedence_and_leaf_shadowing(tmp_path: Path) -> None:
    app = _make_app(
        tmp_path / "pep420",
        cb_code="import python_lib.pkg.sub\nRES = python_lib.pkg.ORIGIN\n",
        extra={
            "python_lib/pkg.py": "ORIGIN = 'leaf'\n",
            "python_lib/pkg/__init__.py": "ORIGIN = 'package'\n",
            "python_lib/pkg/sub.py": "SUB = 1\n",
        },
    )
    bundle_python_lib(app)
    shutil.rmtree(app / "python_lib")
    assert exec_isolated(app / _CB_REL, "RES") == "package"

    shadowed = _make_app(
        tmp_path / "shadowed",
        cb_code="import python_lib.leaf.child\n",
        extra={
            "python_lib/leaf.py": "X = 1\n",
            "python_lib/leaf/child.py": "Y = 2\n",
        },
    )
    with pytest.raises(PythonBundlerError, match="Missing shared module"):
        bundle_python_lib(shadowed)


@pytest.mark.parametrize(
    ("case_id", "cb_code", "lib_files", "match"),
    [
        (
            "missing_direct",
            "import python_lib.missing\n",
            {"python_lib/a.py": "X = 1\n"},
            "Missing shared module 'python_lib.missing'",
        ),
        (
            "missing_namespace_child",
            "from python_lib.ns import missing\n",
            {"python_lib/ns/ok.py": "X = 1\n"},
            "Missing shared module 'python_lib.ns.missing'",
        ),
        (
            "escaping_relative",
            "import python_lib.a\n",
            {"python_lib/a.py": "from .. import nope\n"},
            "escapes python_lib",
        ),
        (
            "cycle_two_modules",
            "import python_lib.a\n",
            {
                "python_lib/a.py": "import python_lib.b\n",
                "python_lib/b.py": "import python_lib.a\n",
            },
            "Circular python_lib import",
        ),
        (
            "cycle_init_child",
            "import python_lib.pkg.child\n",
            {
                "python_lib/pkg/__init__.py": "import python_lib.pkg.child\n",
                "python_lib/pkg/child.py": "import python_lib.pkg\nX = 1\n",
            },
            "Circular python_lib import",
        ),
        (
            "syntax_error_shared",
            "import python_lib.bad\n",
            {"python_lib/bad.py": "def broken(:\n    pass\n"},
            "not valid Python",
        ),
        (
            "top_level_return_shared",
            "import python_lib.ret\n",
            {"python_lib/ret.py": "return 1\n"},
            "not valid Python",
        ),
        (
            "null_byte_entrypoint",
            "import python_lib.a\nX = '\x00'\n",
            {"python_lib/a.py": "X = 1\n"},
            "not valid Python",
        ),
        (
            "null_byte_shared",
            "import python_lib.bad\n",
            {"python_lib/bad.py": "X = 1\x00\n"},
            "not valid Python",
        ),
    ],
)
def test_validation_errors(
    tmp_path: Path,
    case_id: str,
    cb_code: str,
    lib_files: dict[str, str],
    match: str,
) -> None:
    app = _make_app(tmp_path / case_id, cb_code=cb_code, extra=lib_files)
    with pytest.raises(PythonBundlerError, match=match):
        bundle_python_lib(app)


def test_size_budget_and_invalid_arguments(tmp_path: Path) -> None:
    app = _make_app(
        tmp_path / "size",
        extra={"python_lib/a.py": "VALUE = '" + ("x" * 200) + "'\n"},
    )
    with pytest.raises(PythonBundlerError, match="max_file_bytes"):
        bundle_python_lib(app, max_file_bytes=0)
    with pytest.raises(PythonBundlerError, match="exceeds size budget"):
        bundle_python_lib(app, max_file_bytes=128)

    file_not_dir = tmp_path / "not_dir"
    _make_app(file_not_dir, extra={"python_lib": "plain file\n"})
    with pytest.raises(PythonBundlerError, match="Expected directory"):
        bundle_python_lib(file_not_dir)


def test_rejects_symlinks_and_path_escapes(tmp_path: Path) -> None:
    outside = tmp_path / "outside.py"
    outside.write_text("SECRET = 1\n", encoding="utf-8")

    # Symlink inside python_lib/
    app1 = _make_app(
        tmp_path / "sym_lib", extra={"python_lib/ok.py": "VALUE = 1\n"}
    )
    os.symlink(outside, app1 / "python_lib" / "leak.py")
    with pytest.raises(PythonBundlerError, match="Symlink"):
        bundle_python_lib(app1)

    # Symlinked entrypoint
    app2 = _make_app(
        tmp_path / "sym_ep", extra={"python_lib/a.py": "VALUE = 1\n"}
    )
    (app2 / _CB_REL).unlink()
    os.symlink(outside, app2 / _CB_REL)
    with pytest.raises(PythonBundlerError, match=r"escapes|Symlink"):
        bundle_python_lib(app2)

    # Escaping manifest path ref
    app3 = write_tree(
        tmp_path / "escape_ref",
        {
            "python_lib/a.py": "VALUE = 1\n",
            "agents/root/root.json": {
                "displayName": "root",
                "beforeModelCallbacks": [{"pythonCode": "../../../outside.py"}],
            },
        },
    )
    with pytest.raises(PythonBundlerError, match="escapes"):
        bundle_python_lib(app3)


@pytest.mark.skipif(
    os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="POSIX non-root chmod permission check",
)
@pytest.mark.parametrize(
    ("case", "extra", "lock_rel", "lock_mode", "restore_mode"),
    [
        (
            "dir",
            {"python_lib/sub/a.py": "VALUE = 1\n"},
            "python_lib/sub",
            0o000,
            0o755,
        ),
        (
            "file",
            {"python_lib/a.py": "VALUE = 1\n"},
            "python_lib/a.py",
            0o000,
            0o644,
        ),
        (
            "agent_subdir",
            {"python_lib/a.py": "VALUE = 1\n"},
            "agents/root",
            0o000,
            0o755,
        ),
        (
            "agent_subdir_noexec",
            {"python_lib/a.py": "VALUE = 1\n"},
            "agents/root",
            0o444,
            0o755,
        ),
        (
            "tool_subdir",
            {
                "python_lib/a.py": "VALUE = 1\n",
                "tools/calc/calc.json": {
                    "displayName": "calc",
                    "pythonFunction": {"pythonCode": _TOOL_REL},
                },
                _TOOL_REL: "import python_lib.a\n",
            },
            "tools/calc",
            0o000,
            0o755,
        ),
    ],
)
def test_unreadable_directory_and_file_raise_bundler_error(
    tmp_path: Path,
    case: str,
    extra: dict[str, str | dict[str, Any]],
    lock_rel: str,
    lock_mode: int,
    restore_mode: int,
) -> None:
    app = _make_app(tmp_path / f"locked_{case}", extra=extra)
    target = app / lock_rel
    os.chmod(target, lock_mode)
    try:
        with pytest.raises(PythonBundlerError, match="Cannot"):
            bundle_python_lib(app)
    finally:
        os.chmod(target, restore_mode)


@pytest.mark.usefixtures("isolated_python_lib")
def test_type_checking_else_not_branches_and_stale_none_sentinel(
    tmp_path: Path,
) -> None:
    app = _make_app(
        tmp_path / "tc_branches",
        cb_code=(
            "import typing\n"
            "if typing.TYPE_CHECKING:\n"
            "    import python_lib.missing_type\n"
            "else:\n"
            "    import python_lib.from_else\n"
            "if not typing.TYPE_CHECKING:\n"
            "    import python_lib.from_not\n"
            "else:\n"
            "    import python_lib.missing_other\n"
            "OUT = (python_lib.from_else.A, python_lib.from_not.B)\n"
        ),
        extra={
            "python_lib/from_else.py": "A = 10\n",
            "python_lib/from_not.py": "B = 20\n",
        },
    )
    bundle_python_lib(app)
    shutil.rmtree(app / "python_lib")
    sys.modules["python_lib.from_else"] = None  # type: ignore[assignment]
    ns = {}
    exec(compile((app / _CB_REL).read_text("utf-8"), "cb.py", "exec"), ns)
    assert ns["OUT"] == (10, 20)


def test_deduplicates_shared_callback_and_supports_snake_case_yml(
    tmp_path: Path,
) -> None:
    shared_cb = "agents/shared_cb.py"
    app = write_tree(
        tmp_path / "dedup",
        {
            "python_lib/util.py": "VAL = 99\n",
            "python_lib/bad-name.py": "IGNORED = True\n",
            shared_cb: "from python_lib.util import VAL\nOUT = VAL\n",
            "agents/a1/a1.yml": (
                "display_name: a1\n"
                "before_model_callbacks:\n"
                f"  - python_code: {shared_cb}\n"
            ),
            "agents/a2/a2.yaml": (
                "display_name: a2\n"
                "before_model_callbacks:\n"
                f"  - python_code: {shared_cb}\n"
            ),
            "agents/list_only.json": "[]\n",
        },
    )
    report = bundle_python_lib(app)
    assert tuple(report.bundled_bytes) == (shared_cb,)
    staged = (app / shared_cb).read_text("utf-8")
    assert staged.count("def _cxas_load_python_lib():") == 1
    shutil.rmtree(app / "python_lib")
    assert exec_isolated(app / shared_cb, "OUT") == "99"


@pytest.mark.parametrize(
    ("case", "extra", "match"),
    [
        (
            "non_utf8_shared",
            {"python_lib/a.py": b"\xff\xfe\x00"},
            "Cannot read",
        ),
        (
            "non_utf8_ep",
            {"python_lib/a.py": "X = 1\n", _CB_REL: b"\xff\xfe"},
            "Cannot read",
        ),
        (
            "corrupt_manifest",
            {"python_lib/a.py": "X = 1\n", "agents/root/root.json": "{bad"},
            "Cannot read",
        ),
    ],
)
def test_corrupt_files_and_manifests_fail_closed(
    tmp_path: Path, case: str, extra: dict[str, str | bytes], match: str
) -> None:
    app = _make_app(tmp_path / case, extra=extra)
    with pytest.raises(PythonBundlerError, match=match):
        bundle_python_lib(app)


def test_rejects_root_external_and_intraroot_symlinks(tmp_path: Path) -> None:
    real_app = _make_app(
        tmp_path / "real_app", extra={"python_lib/a.py": "VALUE = 1\n"}
    )
    sym_stage = tmp_path / "stage_link"
    os.symlink(real_app, sym_stage)
    with pytest.raises(PythonBundlerError, match="Symlink"):
        bundle_python_lib(sym_stage)

    real_lib = write_tree(tmp_path / "ext_lib", {"a.py": "VALUE = 1\n"})
    sym_lib = tmp_path / "lib_link"
    os.symlink(real_lib, sym_lib)
    with pytest.raises(PythonBundlerError, match="Symlink"):
        bundle_python_lib(real_app, python_lib_dir=sym_lib)

    intra = _make_app(
        tmp_path / "intra",
        extra={
            "python_lib/a.py": "VALUE = 1\n",
            "agents/root/real_cb.py": "import python_lib.a\n",
        },
    )
    (intra / _CB_REL).unlink()
    os.symlink(intra / "agents/root/real_cb.py", intra / _CB_REL)
    with pytest.raises(PythonBundlerError, match="Symlink"):
        bundle_python_lib(intra)


def test_pooled_process_multi_entrypoint_preserves_siblings_and_shared_types(
    tmp_path: Path,
) -> None:
    cb2_rel = "agents/root/after_model_callbacks/cb2/python_code.py"
    app = write_tree(
        tmp_path / "pooled",
        {
            "agents/root/root.json": {
                "displayName": "root",
                "beforeModelCallbacks": [{"pythonCode": _CB_REL}],
                "afterModelCallbacks": [{"pythonCode": cb2_rel}],
            },
            _CB_REL: (
                "from python_lib.shared import CustomErr, make_err\n"
                "def call_a():\n"
                "    import python_lib.a\n"
                "    return python_lib.a.VAL\n"
                "def call_sub1():\n"
                "    import python_lib.pkg.sub1\n"
                "    return python_lib.pkg.sub1.VAL\n"
                "def make():\n"
                "    return make_err()\n"
            ),
            cb2_rel: (
                "import python_lib.b\n"
                "import python_lib.pkg.sub2\n"
                "from python_lib.shared import CustomErr\n"
                "VAL_B = (python_lib.b.VAL, python_lib.pkg.sub2.VAL)\n"
            ),
            "python_lib/__init__.py": "",
            "python_lib/a.py": "VAL = 'A'\n",
            "python_lib/b.py": "VAL = 'B'\n",
            "python_lib/pkg/__init__.py": "",
            "python_lib/pkg/sub1.py": "VAL = 'sub1'\n",
            "python_lib/pkg/sub2.py": "VAL = 'sub2'\n",
            "python_lib/shared.py": (
                "class CustomErr(Exception):\n"
                "    pass\n"
                "def make_err():\n"
                "    return CustomErr('boom')\n"
            ),
        },
    )
    bundle_python_lib(app)
    shutil.rmtree(app / "python_lib")
    script = (
        "import pathlib\n"
        f"s1 = pathlib.Path({(app / _CB_REL).as_posix()!r}).read_text('utf-8')\n"
        f"s2 = pathlib.Path({(app / cb2_rel).as_posix()!r}).read_text('utf-8')\n"
        "ns1, ns2 = {}, {}\n"
        "exec(compile(s1, 'cb1.py', 'exec'), ns1)\n"
        "exec(compile(s2, 'cb2.py', 'exec'), ns2)\n"
        "print((ns1['call_a'](), ns1['call_sub1'](), "
        "isinstance(ns1['make'](), ns2['CustomErr'])))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    assert proc.stdout.strip() == "('A', 'sub1', True)"


def test_package_init_submodule_reexports_bundle_without_false_cycle(
    tmp_path: Path,
) -> None:
    app = _make_app(
        tmp_path / "barrel_init",
        cb_code=(
            "from python_lib import greet\n"
            "from python_lib.pkg import helper\n"
            "OUT = (greet('Ada'), helper())\n"
        ),
        extra={
            "python_lib/__init__.py": (
                "from .branding import greet\n__all__ = ['greet']\n"
            ),
            "python_lib/branding.py": (
                "def greet(name: str) -> str:\n    return f'Hello, {name}!'\n"
            ),
            "python_lib/other.py": "VALUE = 42\n",
            "python_lib/pkg/__init__.py": "from .sub import helper\n",
            "python_lib/pkg/sub.py": (
                "def helper() -> str:\n    return 'pkg-sub'\n"
            ),
            "tools/calc/calc.json": {
                "displayName": "calc",
                "pythonFunction": {"pythonCode": _TOOL_REL},
            },
            _TOOL_REL: "from python_lib.other import VALUE\nTOOL_OUT = VALUE\n",
        },
    )
    bundle_python_lib(app)
    shutil.rmtree(app / "python_lib")
    assert exec_isolated(app / _CB_REL, "OUT") == "('Hello, Ada!', 'pkg-sub')"
    assert exec_isolated(app / _TOOL_REL, "TOOL_OUT") == "42"


def test_from_import_preserves_package_init_symbol_over_same_named_submodule(
    tmp_path: Path,
) -> None:
    app = _make_app(
        tmp_path / "init_symbol_shadow",
        cb_code="from python_lib.pkg import foo\nOUT = foo()\n",
        extra={
            "python_lib/pkg/__init__.py": (
                "def foo() -> str:\n    return 'from_init'\n"
            ),
            "python_lib/pkg/foo.py": "VAL = 'from_submod'\n",
        },
    )
    bundle_python_lib(app)
    shutil.rmtree(app / "python_lib")
    assert exec_isolated(app / _CB_REL, "OUT") == "from_init"


@pytest.mark.skipif(
    sys.version_info < (3, 12),
    reason="Python <3.12 compiler rejects relative __future__ imports",
)
def test_relative_dunder_future_import_not_treated_as_future_header(
    tmp_path: Path,
) -> None:
    app = _make_app(
        tmp_path / "rel_future",
        cb_code="from .__future__ import something\nimport python_lib.a\n",
        extra={"python_lib/a.py": "VALUE = 1\n"},
    )
    bundle_python_lib(app)
    staged = (app / _CB_REL).read_text(encoding="utf-8")
    assert staged.index("# --- bundled python_lib") < staged.index(
        "from .__future__ import something"
    )


def test_import_submodule_binds_parent_attr_when_init_defines_same_name(
    tmp_path: Path,
) -> None:
    cb2_rel = "agents/root/after_model_callbacks/cb2/python_code.py"
    app = write_tree(
        tmp_path / "import_submod_shadow",
        {
            "agents/root/root.json": {
                "displayName": "root",
                "beforeModelCallbacks": [{"pythonCode": _CB_REL}],
                "afterModelCallbacks": [{"pythonCode": cb2_rel}],
            },
            _CB_REL: "from python_lib.pkg import foo\nOUT1 = foo()\n",
            cb2_rel: "import python_lib.pkg.foo\nOUT2 = python_lib.pkg.foo.VAL\n",
            "python_lib/__init__.py": "",
            "python_lib/pkg/__init__.py": (
                "def foo() -> str:\n    return 'from_init'\n"
            ),
            "python_lib/pkg/foo.py": "VAL = 'from_submod'\n",
        },
    )
    bundle_python_lib(app)
    shutil.rmtree(app / "python_lib")
    assert exec_isolated(app / cb2_rel, "OUT2") == "from_submod"
    script = (
        "import pathlib\n"
        f"s1 = pathlib.Path({(app / _CB_REL).as_posix()!r}).read_text('utf-8')\n"
        f"s2 = pathlib.Path({(app / cb2_rel).as_posix()!r}).read_text('utf-8')\n"
        "ns1, ns2 = {}, {}\n"
        "exec(compile(s1, 'cb1.py', 'exec'), ns1)\n"
        "exec(compile(s2, 'cb2.py', 'exec'), ns2)\n"
        "print((ns1['OUT1'], ns2['OUT2']))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    assert proc.stdout.strip() == "('from_init', 'from_submod')"


def test_from_import_package_init_symbol_does_not_execute_same_named_submodule(
    tmp_path: Path,
) -> None:
    app = _make_app(
        tmp_path / "init_symbol_no_submod_exec",
        cb_code="from python_lib.pkg import foo\nOUT = foo()\n",
        extra={
            "python_lib/pkg/__init__.py": (
                "def foo() -> str:\n    return 'from_init'\n"
            ),
            "python_lib/pkg/foo.py": (
                "raise RuntimeError('unused sibling submodule executed')\n"
            ),
        },
    )
    bundle_python_lib(app)
    shutil.rmtree(app / "python_lib")
    assert exec_isolated(app / _CB_REL, "OUT") == "from_init"


def test_pooled_process_reloads_unchanged_dependent_when_shared_module_changes(
    tmp_path: Path,
) -> None:
    cb_code = (
        "from python_lib.shared import Err\n"
        "from python_lib.consumer import OUT, make\n"
        "RES = (OUT, isinstance(make(), Err))\n"
    )
    consumer_src = (
        "from python_lib.shared import Err, VAL\n"
        "OUT = f'got:{VAL}'\n"
        "def make():\n"
        "    return Err('boom')\n"
    )
    app_v1 = _make_app(
        tmp_path / "reload_v1",
        cb_code=cb_code,
        extra={
            "python_lib/__init__.py": "",
            "python_lib/shared.py": (
                "class Err(Exception):\n    pass\nVAL = 'v1'\n"
            ),
            "python_lib/consumer.py": consumer_src,
        },
    )
    app_v2 = _make_app(
        tmp_path / "reload_v2",
        cb_code=cb_code,
        extra={
            "python_lib/__init__.py": "",
            "python_lib/shared.py": (
                "class Err(Exception):\n    pass\nVAL = 'v2'\n"
            ),
            "python_lib/consumer.py": consumer_src,
        },
    )
    bundle_python_lib(app_v1)
    bundle_python_lib(app_v2)
    shutil.rmtree(app_v1 / "python_lib")
    shutil.rmtree(app_v2 / "python_lib")
    script = (
        "import pathlib\n"
        f"s1 = pathlib.Path({(app_v1 / _CB_REL).as_posix()!r}).read_text('utf-8')\n"
        f"s2 = pathlib.Path({(app_v2 / _CB_REL).as_posix()!r}).read_text('utf-8')\n"
        "ns1, ns2 = {}, {}\n"
        "exec(compile(s1, 'v1.py', 'exec'), ns1)\n"
        "exec(compile(s2, 'v2.py', 'exec'), ns2)\n"
        "print((ns1['RES'], ns2['RES']))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    assert proc.stdout.strip() == "(('got:v1', True), ('got:v2', True))"
