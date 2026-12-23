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

"""Tests for the inline ``python_lib`` bundler."""

from __future__ import annotations

import ast
import json
import linecache
import os
import shutil
import subprocess
import sys
from typing import TYPE_CHECKING, Any

import pytest

from cxas_scrapi.core.contracts import PythonLibSummary
from cxas_scrapi.core.python_bundler import (
    BUNDLE_END_MARKER,
    BUNDLE_START_MARKER,
    MAX_BUNDLE_BYTES_PER_FILE,
    PythonBundlerError,
    bundle_python_lib,
    inspect_shared_bundle,
)

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

CB_REL = "agents/root_agent/before_model_callbacks/cb/python_code.py"
TOOL_REL = "tools/lookup/python_function/python_code.py"
GUARDRAIL_REL = "guardrails/pii_guard/python_code.py"
PLIB = {
    "python_lib/guards.py": (
        "from .common import x\ndef check(): return x()\n"
    ),
    "python_lib/common.py": "def x(): return 42\n",
    "python_lib/sub/__init__.py": "from python_lib.sub import leaf\n",
    "python_lib/sub/leaf.py": 'V = "leaf"\n',
    "python_lib/unused.py": "import json\n",
}
EP_SRC = (
    '"""Callback."""\n'
    "from __future__ import annotations\n"
    "import python_lib.guards\n"
    "from python_lib import sub\n"
    "def before_model_callback(cb, req):\n"
    "    return python_lib.guards.check(), sub.leaf.V\n"
)


def _write(root: Path, files: Mapping[str, str | bytes]) -> Path:
    for rel, body in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(body, bytes):
            path.write_bytes(body)
        else:
            path.write_text(body, encoding="utf-8")
    return root


def _app(tmp_path: Path, ep_src: str = EP_SRC, **extra: str) -> Path:
    return _write(tmp_path / "app", {**PLIB, CB_REL: ep_src, **extra})


def _block(text: str) -> str:
    start = text.index(BUNDLE_START_MARKER)
    return text[start : text.index(BUNDLE_END_MARKER) + len(BUNDLE_END_MARKER)]


def _run_isolated(script: Path) -> str:
    proc = subprocess.run(
        [sys.executable, "-I", str(script)],
        capture_output=True,
        text=True,
        check=False,
        cwd=script.parent,
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


def test_absent_python_lib_is_noop(tmp_path: Path) -> None:
    app = _write(tmp_path / "app", {CB_REL: "import json\n"})
    report = bundle_python_lib(app)
    assert report.summary() == PythonLibSummary(False, False, ())
    assert report.python_lib_files == ()
    assert (app / CB_REL).read_text() == "import json\n"


def test_bundle_closure_block_layout_and_report(tmp_path: Path) -> None:
    app = _app(tmp_path)
    report = bundle_python_lib(app)
    text = (app / CB_REL).read_text()
    assert report.summary() == PythonLibSummary(
        True, False, ((CB_REL, len(_block(text).encode()) + 1),)
    )
    assert sorted(
        p.relative_to(app).as_posix() for p in report.python_lib_files
    ) == sorted(PLIB)
    # Header (docstring + __future__) stays above the block.
    assert text.index("from __future__") < text.index(BUNDLE_START_MARKER)
    assert text.index(BUNDLE_END_MARKER) < text.index("import python_lib")
    insp = inspect_shared_bundle(app / CB_REL)
    assert insp.error is None
    assert sorted(insp.bundled_modules) == [
        "python_lib",
        "python_lib.common",
        "python_lib.guards",
        "python_lib.sub",
        "python_lib.sub.leaf",
    ]
    assert insp.bundled_modules["python_lib.common"] == (
        PLIB["python_lib/common.py"],
        False,
    )
    assert insp.bundled_modules["python_lib.sub"] == (
        PLIB["python_lib/sub/__init__.py"],
        True,
    )
    assert "unused" not in text


def test_bundled_entrypoint_runs_in_isolated_subprocess(tmp_path: Path) -> None:
    app = _app(tmp_path, EP_SRC + "print(before_model_callback(None, None))\n")
    bundle_python_lib(app)
    shutil.rmtree(app / "python_lib")
    assert _run_isolated(app / CB_REL) == "(42, 'leaf')"


@pytest.mark.usefixtures("isolated_python_lib")
def test_rebundle_is_idempotent_and_replaces_stale_block(
    tmp_path: Path,
) -> None:
    app = _app(tmp_path)
    bundle_python_lib(app)
    first = (app / CB_REL).read_bytes()
    bundle_python_lib(app)
    assert (app / CB_REL).read_bytes() == first
    (app / "python_lib/common.py").write_text("def x(): return 7\n")
    bundle_python_lib(app)
    second = (app / CB_REL).read_text()
    assert second.count(BUNDLE_START_MARKER) == 1
    assert "return 7" in second
    assert "return 42" not in second
    ns: dict[str, Any] = {}
    exec(second, ns)
    assert ns["before_model_callback"](None, None) == (7, "leaf")


def test_native_python_env_strips_block_and_still_validates(
    tmp_path: Path,
) -> None:
    app = _app(tmp_path)
    (app / "pythonEnvFiles").mkdir()
    bundle_python_lib(app)
    report = bundle_python_lib(app, native_python_env=True)
    assert report.summary() == PythonLibSummary(True, True, ())
    assert (app / CB_REL).read_text() == EP_SRC
    (app / CB_REL).write_text("import python_lib.missing\n")
    with pytest.raises(PythonBundlerError, match=r"python_lib\.missing"):
        bundle_python_lib(app, native_python_env=True)


def test_discovers_tool_guardrail_and_manifest_entrypoints(
    tmp_path: Path,
) -> None:
    app = _app(
        tmp_path,
        **{
            TOOL_REL: "import python_lib.common\n",
            GUARDRAIL_REL: "from python_lib.common import x\n",
            "agents/root_agent/root_agent.json": json.dumps(
                {
                    "displayName": "root_agent",
                    "beforeAgentCallbacks": [
                        {"pythonCode": "hooks/before_agent.py"}
                    ],
                }
            ),
            "agents/root_agent/hooks/before_agent.py": "import python_lib.sub\n",
            "agents/root_agent/.hidden/python_code.py": "import python_lib.nope\n",
        },
    )
    report = bundle_python_lib(app)
    assert sorted(report.bundled_bytes) == sorted(
        [
            CB_REL,
            TOOL_REL,
            GUARDRAIL_REL,
            "agents/root_agent/hooks/before_agent.py",
        ]
    )
    assert (
        "import python_lib.nope"
        in (app / "agents/root_agent/.hidden/python_code.py").read_text()
    )


def test_entrypoint_without_python_lib_imports_is_untouched(
    tmp_path: Path,
) -> None:
    app = _app(
        tmp_path, "import json\nif TYPE_CHECKING:\n    import python_lib.x\n"
    )
    assert bundle_python_lib(app).bundled_bytes == {}
    assert BUNDLE_START_MARKER not in (app / CB_REL).read_text()


@pytest.mark.parametrize(
    ("src", "match"),
    [
        ("import python_lib.missing\n", r"python_lib\.missing.*line 1"),
        (
            "from python_lib import nope_pkg\nx = nope_pkg\n",
            r"python_lib\.nope_pkg",
        ),
        (
            "from python_lib.common import *\nimport python_lib.sub.gone\n",
            r"sub\.gone",
        ),
    ],
)
def test_unresolved_python_lib_import_rejected(
    tmp_path: Path, src: str, match: str
) -> None:
    app = _app(tmp_path, src)
    with pytest.raises(PythonBundlerError, match=match):
        bundle_python_lib(app)


def test_optional_and_attribute_imports_resolve(tmp_path: Path) -> None:
    src = (
        "from python_lib.common import x\n"
        "try:\n    import python_lib.optional_extra\nexcept ImportError:\n    pass\n"
    )
    app = _app(tmp_path, src)
    assert CB_REL in bundle_python_lib(app).bundled_bytes


def test_transitive_unresolved_import_in_shared_module_rejected(
    tmp_path: Path,
) -> None:
    app = _app(tmp_path, **{"python_lib/guards.py": "from .nowhere import y\n"})
    with pytest.raises(PythonBundlerError, match=r"python_lib\.nowhere"):
        bundle_python_lib(app)


@pytest.mark.parametrize(
    ("rel", "body"),
    [
        ("python_lib/common.py", "def broken(:\n"),
        ("python_lib/unused.py", "return 1\n"),
        ("python_lib/common.py", b"\xff\xfe\x00bad"),
        ("python_lib/common.py", b"x = 1\x00\n"),
        (CB_REL, "def broken(:\n"),
    ],
    ids=[
        "syntax",
        "unused_top_level_return",
        "non_utf8",
        "null_byte",
        "entrypoint",
    ],
)
def test_invalid_sources_rejected(
    tmp_path: Path, rel: str, body: str | bytes
) -> None:
    app = _app(tmp_path)
    _write(app, {rel: body})
    with pytest.raises(
        PythonBundlerError, match=r"not valid Python|Cannot read"
    ):
        bundle_python_lib(app)


def test_symlinks_rejected(tmp_path: Path) -> None:
    secret = tmp_path / "secret.py"
    secret.write_text("SECRET = 1\n")
    app = _app(tmp_path, "import python_lib.leak\n")
    os.symlink(secret, app / "python_lib/leak.py")
    with pytest.raises(PythonBundlerError, match="Symlinks are not permitted"):
        bundle_python_lib(app)
    os.unlink(app / "python_lib/leak.py")
    (app / CB_REL).unlink()
    os.symlink(secret, app / CB_REL)
    with pytest.raises(PythonBundlerError, match="Symlinks are not permitted"):
        bundle_python_lib(app)


def test_bundle_size_cap(tmp_path: Path) -> None:
    big = "X = " + repr("y" * MAX_BUNDLE_BYTES_PER_FILE) + "\n"
    app = _app(
        tmp_path, "import python_lib.big\n", **{"python_lib/big.py": big}
    )
    with pytest.raises(PythonBundlerError, match="exceeds"):
        bundle_python_lib(app)


def test_crlf_and_missing_trailing_newline_preserved(tmp_path: Path) -> None:
    app = _app(
        tmp_path,
        "from __future__ import annotations\r\nimport python_lib.common",
    )
    bundle_python_lib(app)
    raw = (app / CB_REL).read_bytes()
    assert b"\n" not in raw.replace(b"\r\n", b"")
    assert raw.endswith(b"import python_lib.common")


def test_unbalanced_markers_rejected_and_inspect_reports(
    tmp_path: Path,
) -> None:
    app = _app(tmp_path, f"{BUNDLE_START_MARKER}\nimport python_lib.common\n")
    with pytest.raises(PythonBundlerError, match="Unbalanced"):
        bundle_python_lib(app)
    insp = inspect_shared_bundle(app / CB_REL)
    assert not insp.has_bundle
    assert insp.error is not None
    assert inspect_shared_bundle(app / "python_lib/common.py").error is None
    assert not inspect_shared_bundle(app / "python_lib/common.py").has_bundle
    bundle_python_lib(_app(tmp_path / "ok"))
    ok = tmp_path / "ok/app" / CB_REL
    ok.write_text(ok.read_text().replace("_modules = {", "_modules = {1: (", 1))
    bad = inspect_shared_bundle(ok)
    assert bad.has_bundle
    assert bad.error is not None


def test_inspect_reports_non_dict_modules_table(tmp_path: Path) -> None:
    bundle_python_lib(_app(tmp_path))
    cb = tmp_path / "app" / CB_REL
    text = cb.read_text()
    start = text.index("_modules = {")
    end = text.index("\n", text.index("}", start))
    cb.write_text(text[:start] + "_modules = [1, 2]" + text[end:])
    bad = inspect_shared_bundle(cb)
    assert bad.has_bundle
    assert bad.error is not None
    assert "must be a dict" in bad.error


def test_statement_on_header_line_rejected(tmp_path: Path) -> None:
    app = _app(
        tmp_path,
        "from __future__ import annotations; import python_lib.common\n",
    )
    with pytest.raises(PythonBundlerError, match="header line"):
        bundle_python_lib(app)


@pytest.mark.parametrize("separator", ["\x0c", "\u2028", "\x85", "\x1c"])
@pytest.mark.usefixtures("isolated_python_lib")
def test_non_python_line_breaks_in_docstring_do_not_shift_block(
    tmp_path: Path, separator: str
) -> None:
    # ``str.splitlines`` breaks on these, the Python tokenizer does not.
    src = (
        f'"""Doc{separator}page two."""\n'
        "import python_lib.common\n"
        "def run(): return python_lib.common.x()\n"
    )
    app = _app(tmp_path, src)
    bundle_python_lib(app)
    text = (app / CB_REL).read_text()
    tree = ast.parse(text)
    assert BUNDLE_START_MARKER not in (ast.get_docstring(tree) or "")
    assert text.index(BUNDLE_END_MARKER) < text.index("import python_lib")
    ns: dict[str, Any] = {}
    exec(text, ns)
    assert ns["run"]() == 42
    assert inspect_shared_bundle(app / CB_REL).bundled_modules.keys() == {
        "python_lib",
        "python_lib.common",
    }


@pytest.mark.usefixtures("isolated_python_lib")
def test_bundled_loader_exposes_source_for_tracebacks(tmp_path: Path) -> None:
    app = _app(
        tmp_path,
        "import python_lib.common\ndef run(): return python_lib.common.x()\n",
    )
    bundle_python_lib(app)
    ns: dict[str, Any] = {}
    exec((app / CB_REL).read_text(), ns)
    ns["run"]()
    mod = sys.modules["python_lib.common"]
    assert (
        mod.__loader__.get_source("python_lib.common")
        == PLIB["python_lib/common.py"]
    )
    assert linecache.getlines(mod.__file__, mod.__dict__) == [
        "def x(): return 42\n"
    ]


def test_relative_import_escaping_python_lib_rejected(tmp_path: Path) -> None:
    app = _app(
        tmp_path,
        "import python_lib.guards\n",
        **{"python_lib/guards.py": "from ..outside import y\n"},
    )
    with pytest.raises(PythonBundlerError, match=r"escapes python_lib"):
        bundle_python_lib(app)
