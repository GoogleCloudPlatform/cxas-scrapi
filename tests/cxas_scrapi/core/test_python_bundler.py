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
import concurrent.futures
import json
import linecache
import os
import shutil
import subprocess
import sys
import threading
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


def test_bundle_report_and_block_layout(tmp_path: Path) -> None:
    app = _app(tmp_path)
    report = bundle_python_lib(app)
    text = (app / CB_REL).read_text()
    assert report.summary() == PythonLibSummary(
        True, False, ((CB_REL, len(_block(text).encode()) + 1),)
    )
    assert sorted(
        p.relative_to(app).as_posix() for p in report.python_lib_files
    ) == sorted(k for k in PLIB if k != "python_lib/unused.py")
    assert report.bundled_sources == ()
    # Header (docstring + __future__) stays above the block.
    assert text.index("from __future__") < text.index(BUNDLE_START_MARKER)
    assert text.index(BUNDLE_END_MARKER) < text.index("import python_lib")
    assert "unused" not in text


def test_bundle_closure_modules_and_inspection(tmp_path: Path) -> None:
    app = _app(tmp_path)
    bundle_python_lib(app)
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
    assert sorted(
        p.relative_to(app).as_posix() for p in report.python_lib_files
    ) == sorted(PLIB)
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


def test_symlinked_roots_broken_python_lib_and_manifest_ref_rejected(
    tmp_path: Path,
) -> None:
    outside = tmp_path / "outside_tools"
    ext_ep = outside / "t" / "python_code.py"
    ext_ep.parent.mkdir(parents=True)
    ext_orig = "import python_lib.common\n"
    ext_ep.write_text(ext_orig, encoding="utf-8")

    app_root_link = _write(
        tmp_path / "app_root_link", {"python_lib/common.py": "X = 1\n"}
    )
    os.symlink(outside, app_root_link / "tools")
    with pytest.raises(PythonBundlerError, match="Symlinks are not permitted"):
        bundle_python_lib(app_root_link)
    assert ext_ep.read_text(encoding="utf-8") == ext_orig

    app_broken = _write(tmp_path / "app_broken", {CB_REL: "import json\n"})
    os.symlink(tmp_path / "missing_target", app_broken / "python_lib")
    with pytest.raises(PythonBundlerError, match="Symlinks are not permitted"):
        bundle_python_lib(app_broken)

    app_manifest_link = _app(
        tmp_path / "app_manifest_link",
        **{
            "agents/root_agent/root_agent.json": json.dumps(
                {
                    "displayName": "root_agent",
                    "beforeAgentCallbacks": [
                        {"pythonCode": "hooks/linked_hook.py"}
                    ],
                }
            ),
            "agents/root_agent/hooks/real_hook.py": "import python_lib.common\n",
        },
    )
    os.symlink(
        app_manifest_link / "agents/root_agent/hooks/real_hook.py",
        app_manifest_link / "agents/root_agent/hooks/linked_hook.py",
    )
    with pytest.raises(PythonBundlerError, match="Symlinks are not permitted"):
        bundle_python_lib(app_manifest_link)


def test_ascii_encoding_cookie_with_non_ascii_python_lib_executes(
    tmp_path: Path,
) -> None:
    ep_ascii = (
        "# -*- coding: ascii -*-\n"
        "import python_lib.branding\n"
        "print(python_lib.branding.LABEL)\n"
    )
    app = _write(
        tmp_path / "app",
        {
            "python_lib/branding.py": (
                "from . import caf\u00e9\n"
                'LABEL = f"{caf\u00e9.NAME} \u2014 \u65e5\u672c\u8a9e"\n'
            ),
            "python_lib/caf\u00e9.py": 'NAME = "Caf\u00e9"\n',
            CB_REL: ep_ascii,
        },
    )
    bundle_python_lib(app)
    shutil.rmtree(app / "python_lib")
    assert _run_isolated(app / CB_REL) == "Caf\u00e9 \u2014 \u65e5\u672c\u8a9e"


def test_missing_python_lib_validates_and_native_env_strips_or_rejects(
    tmp_path: Path,
) -> None:
    app_unresolved = _write(
        tmp_path / "unresolved", {CB_REL: "import python_lib.missing\n"}
    )
    with pytest.raises(PythonBundlerError, match=r"python_lib\.missing"):
        bundle_python_lib(app_unresolved)

    app_bundled = _app(tmp_path / "bundled")
    bundle_python_lib(app_bundled)
    shutil.rmtree(app_bundled / "python_lib")
    with pytest.raises(
        PythonBundlerError, match="no pythonEnvFiles/ directory"
    ):
        bundle_python_lib(app_bundled, native_python_env=True)

    (app_bundled / "pythonEnvFiles").mkdir()
    report = bundle_python_lib(app_bundled, native_python_env=True)
    assert report.summary() == PythonLibSummary(False, True, ())
    assert (app_bundled / CB_REL).read_text(encoding="utf-8") == EP_SRC


def test_module_and_package_directory_collision_rejected(
    tmp_path: Path,
) -> None:
    app = _write(
        tmp_path / "app",
        {
            "python_lib/foo.py": "A = 1\n",
            "python_lib/foo/bar.py": "B = 2\n",
            CB_REL: "import python_lib.foo.bar\n",
        },
    )
    with pytest.raises(
        PythonBundlerError, match=r"python_lib\.foo.*both a \.py file"
    ):
        bundle_python_lib(app)


def test_transitive_closure_error_ordering_is_deterministic(
    tmp_path: Path,
) -> None:
    app = _write(
        tmp_path / "app",
        {
            "python_lib/a_mod.py": "import python_lib.missing_a\n",
            "python_lib/z_mod.py": "import python_lib.missing_z\n",
            CB_REL: "import python_lib.z_mod\nimport python_lib.a_mod\n",
        },
    )
    messages: list[str] = []
    for _ in range(5):
        with pytest.raises(PythonBundlerError) as exc_info:
            bundle_python_lib(app)
        messages.append(str(exc_info.value))
    assert len(set(messages)) == 1
    assert "python_lib.missing_a" in messages[0]


def test_crlf_bundle_byte_count_and_size_cap_reflect_written_bytes(
    tmp_path: Path,
) -> None:
    lf_ep = "import python_lib.big\n"
    crlf_ep = "import python_lib.big\r\n"
    probe = _write(
        tmp_path / "probe",
        {"python_lib/big.py": "X = ''\n", CB_REL: lf_ep},
    )
    probe_report = bundle_python_lib(probe)
    base_lf_bytes = probe_report.bundled_bytes[CB_REL]

    pad = MAX_BUNDLE_BYTES_PER_FILE - base_lf_bytes
    exact_lf_src = f"X = '{'y' * pad}'\n"
    app_lf = _write(
        tmp_path / "app_lf",
        {"python_lib/big.py": exact_lf_src, CB_REL: lf_ep},
    )
    lf_report = bundle_python_lib(app_lf)
    assert lf_report.bundled_bytes[CB_REL] == MAX_BUNDLE_BYTES_PER_FILE

    app_crlf_over = _write(
        tmp_path / "app_crlf_over",
        {"python_lib/big.py": exact_lf_src, CB_REL: crlf_ep},
    )
    with pytest.raises(PythonBundlerError, match="exceeds"):
        bundle_python_lib(app_crlf_over)

    app_crlf_ok = _write(
        tmp_path / "app_crlf_ok",
        {"python_lib/big.py": "X = 'ok'\n", CB_REL: crlf_ep},
    )
    crlf_report = bundle_python_lib(app_crlf_ok)
    written_block = _block((app_crlf_ok / CB_REL).read_bytes().decode("utf-8"))
    assert crlf_report.bundled_bytes[CB_REL] == len(
        (written_block + "\r\n").encode("utf-8")
    )


def test_malformed_embedded_bundle_without_python_lib_raises(
    tmp_path: Path,
) -> None:
    app = _app(tmp_path)
    bundle_python_lib(app)
    shutil.rmtree(app / "python_lib")
    ep = app / CB_REL
    ep.write_text(
        ep.read_text(encoding="utf-8").replace(
            "_modules = {", "_modules = [", 1
        ),
        encoding="utf-8",
    )
    with pytest.raises(PythonBundlerError, match="Malformed CXAS bundle block"):
        bundle_python_lib(app)


@pytest.mark.parametrize(
    ("init_rel", "ep_src", "init_src"),
    [
        ("python_lib/__init__.py", "from python_lib import helprs\n", "\n"),
        (
            "python_lib/__init__.py",
            "from python_lib import helprs\n",
            '# Copyright 2026 Google LLC\n# Licensed under Apache 2.0.\n"""Shared lib."""\n',
        ),
        (
            "python_lib/__init__.py",
            "from python_lib import helprs\n",
            "from __future__ import annotations\n",
        ),
        (
            "python_lib/sub/__init__.py",
            "from python_lib.sub import helprs\n",
            "\n",
        ),
        (
            "python_lib/sub/__init__.py",
            "from python_lib.sub import helprs\n",
            '# Copyright 2026 Google LLC\n"""Subpackage."""\nfrom __future__ import annotations\n',
        ),
    ],
    ids=[
        "root_newline",
        "root_license_docstring",
        "root_future_only",
        "sub_newline",
        "sub_license_docstring_future",
    ],
)
def test_empty_init_variants_reject_unresolved_from_import(
    tmp_path: Path, init_rel: str, ep_src: str, init_src: str
) -> None:
    app = _app(tmp_path, ep_src, **{init_rel: init_src})
    with pytest.raises(
        PythonBundlerError,
        match=r"Unresolved shared Python import 'python_lib\.(sub\.)?helprs'",
    ):
        bundle_python_lib(app)


@pytest.mark.parametrize(
    ("init_rel", "ep_src", "init_src"),
    [
        (
            "python_lib/__init__.py",
            "from python_lib import EXPORT\n",
            "EXPORT = 1\n",
        ),
        (
            "python_lib/sub/__init__.py",
            "from python_lib.sub import EXPORT\n",
            "EXPORT = 1\n",
        ),
        (
            "python_lib/sub/__init__.py",
            "from python_lib.sub import fn\n",
            "from .leaf import fn\n",
        ),
    ],
    ids=["root_symbol", "sub_symbol", "sub_reexport"],
)
def test_non_empty_init_allows_symbol_and_reexport_from_import(
    tmp_path: Path, init_rel: str, ep_src: str, init_src: str
) -> None:
    app = _app(
        tmp_path,
        ep_src,
        **{
            "python_lib/sub/leaf.py": "def fn(): return 1\n",
            init_rel: init_src,
        },
    )
    assert CB_REL in bundle_python_lib(app).bundled_bytes


def _run_callback_batch(
    barrier: threading.Barrier,
    pairs: tuple[tuple[str, int], ...],
    idx: int,
) -> None:
    barrier.wait()
    for step in range(20):
        src, expected = pairs[(idx + step) % len(pairs)]
        ns: dict[str, Any] = {}
        exec(src, ns)
        assert ns["run"]() == expected


@pytest.mark.usefixtures("isolated_python_lib")
def test_concurrent_bundled_callbacks_preserve_meta_path_without_duplicates(
    tmp_path: Path,
) -> None:
    cb_a = "agents/root_agent/before_model_callbacks/cb_a/python_code.py"
    cb_b = "agents/root_agent/before_model_callbacks/cb_b/python_code.py"
    app = _write(
        tmp_path / "app",
        {
            "python_lib/shared.py": "BASE = 10\n",
            "python_lib/alpha.py": "from .shared import BASE\ndef val(): return BASE + 1\n",
            "python_lib/beta.py": "from .shared import BASE\ndef val(): return BASE + 2\n",
            cb_a: "import python_lib.alpha\ndef run(): return python_lib.alpha.val()\n",
            cb_b: "import python_lib.beta\ndef run(): return python_lib.beta.val()\n",
        },
    )
    bundle_python_lib(app)
    src_a = (app / cb_a).read_text(encoding="utf-8")
    src_b = (app / cb_b).read_text(encoding="utf-8")
    shutil.rmtree(app / "python_lib")

    n_threads = 8
    barrier = threading.Barrier(n_threads)
    pairs = ((src_a, 11), (src_b, 12))
    with concurrent.futures.ThreadPoolExecutor(max_workers=n_threads) as pool:
        futures = [
            pool.submit(_run_callback_batch, barrier, pairs, i)
            for i in range(n_threads)
        ]
        for fut in futures:
            fut.result()

    finders = [f for f in sys.meta_path if hasattr(f, "_cxas_bundle")]
    assert len(finders) == 2
    assert len({f._cxas_bundle for f in finders}) == 2


def test_updated_bundle_evicts_stale_and_same_build_pooled_preserves_siblings(
    tmp_path: Path,
) -> None:
    cb_a = "agents/root_agent/before_model_callbacks/cb_a/python_code.py"
    cb_b = "agents/root_agent/before_model_callbacks/cb_b/python_code.py"
    pooled = _write(
        tmp_path / "pooled",
        {
            "python_lib/a.py": "class MarkerA:\n    pass\n",
            "python_lib/b.py": "class MarkerB:\n    pass\n",
            cb_a: "import python_lib.a\ndef marker(): return python_lib.a.MarkerA\n",
            cb_b: "import python_lib.b\ndef marker(): return python_lib.b.MarkerB\n",
        },
    )
    bundle_python_lib(pooled)
    shutil.rmtree(pooled / "python_lib")

    consumer = "from .shared import VAL\ndef read(): return VAL\n"
    ep_read = "import python_lib.consumer\ndef run(): return python_lib.consumer.read()\n"
    v1 = _write(
        tmp_path / "v1",
        {
            "python_lib/shared.py": 'VAL = "v1"\n',
            "python_lib/consumer.py": consumer,
            CB_REL: ep_read,
        },
    )
    bundle_python_lib(v1)
    shutil.rmtree(v1 / "python_lib")

    v2 = _write(
        tmp_path / "v2",
        {
            "python_lib/shared.py": 'VAL = "v2"\n',
            "python_lib/consumer.py": consumer,
            CB_REL: ep_read,
        },
    )
    bundle_python_lib(v2)
    shutil.rmtree(v2 / "python_lib")

    paths_json = json.dumps(
        [
            os.fspath(pooled / cb_a),
            os.fspath(pooled / cb_b),
            os.fspath(v1 / CB_REL),
            os.fspath(v2 / CB_REL),
        ]
    )
    driver = tmp_path / "driver.py"
    driver.write_text(
        "import json, pathlib, sys\n"
        "def _run(path):\n"
        "    ns = {}\n"
        "    exec(pathlib.Path(path).read_text('utf-8'), ns)\n"
        "    return ns\n"
        f"cb_a, cb_b, cb_v1, cb_v2 = json.loads({paths_json!r})\n"
        "na1 = _run(cb_a)\n"
        "mod_a, cls_a = sys.modules['python_lib.a'], na1['marker']()\n"
        "nb1 = _run(cb_b)\n"
        "mod_b = sys.modules['python_lib.b']\n"
        "assert sys.modules['python_lib.a'] is mod_a\n"
        "na2 = _run(cb_a)\n"
        "assert sys.modules['python_lib.a'] is mod_a\n"
        "assert sys.modules['python_lib.b'] is mod_b\n"
        "assert na2['marker']() is cls_a\n"
        "r1 = _run(cb_v1)['run']()\n"
        "r2 = _run(cb_v2)['run']()\n"
        "print(f'{r1},{r2}')\n",
        encoding="utf-8",
    )
    assert _run_isolated(driver) == "v1,v2"
