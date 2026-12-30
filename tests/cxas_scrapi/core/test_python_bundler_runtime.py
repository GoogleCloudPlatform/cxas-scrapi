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

"""Runtime, loader, eviction, and concurrency tests for ``python_lib``."""

from __future__ import annotations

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

from cxas_scrapi.core.python_bundler import (
    BUNDLE_END_MARKER,
    bundle_python_lib,
)
from tests.cxas_scrapi.app_fixtures import write_file

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

CB_REL = "agents/root_agent/before_model_callbacks/cb/python_code.py"
CB_A_REL = "agents/root_agent/before_model_callbacks/cb_a/python_code.py"
CB_B_REL = "agents/root_agent/before_model_callbacks/cb_b/python_code.py"


def _write_tree(root: Path, files: Mapping[str, str | bytes]) -> Path:
    for rel, body in files.items():
        write_file(root / rel, body)
    return root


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


def _bundle_sibling_callbacks(tmp_path: Path) -> tuple[str, str]:
    app = _write_tree(
        tmp_path / "app",
        {
            "python_lib/shared.py": "BASE = 10\n",
            "python_lib/alpha.py": (
                "from .shared import BASE\ndef val(): return BASE + 1\n"
            ),
            "python_lib/beta.py": (
                "from .shared import BASE\ndef val(): return BASE + 2\n"
            ),
            CB_A_REL: (
                "import python_lib.alpha\n"
                "def run(): return python_lib.alpha.val()\n"
            ),
            CB_B_REL: (
                "import python_lib.beta\n"
                "def run(): return python_lib.beta.val()\n"
            ),
        },
    )
    bundle_python_lib(app)
    src_a = (app / CB_A_REL).read_text(encoding="utf-8")
    src_b = (app / CB_B_REL).read_text(encoding="utf-8")
    shutil.rmtree(app / "python_lib")
    return src_a, src_b


def test_bundled_entrypoint_runs_in_isolated_subprocess(tmp_path: Path) -> None:
    app = _write_tree(
        tmp_path / "app",
        {
            "python_lib/guards.py": (
                "from .common import x\ndef check(): return x()\n"
            ),
            "python_lib/common.py": "def x(): return 42\n",
            "python_lib/sub/__init__.py": "from python_lib.sub import leaf\n",
            "python_lib/sub/leaf.py": 'V = "leaf"\n',
            CB_REL: (
                '"""Callback."""\n'
                "from __future__ import annotations\n"
                "import python_lib.guards\n"
                "from python_lib import sub\n"
                "def before_model_callback(cb, req):\n"
                "    return python_lib.guards.check(), sub.leaf.V\n"
                "print(before_model_callback(None, None))\n"
            ),
        },
    )
    bundle_python_lib(app)
    shutil.rmtree(app / "python_lib")
    assert _run_isolated(app / CB_REL) == "(42, 'leaf')"


@pytest.mark.usefixtures("isolated_python_lib")
def test_bundled_loader_exposes_source_for_tracebacks(tmp_path: Path) -> None:
    common_src = "def x(): return 42\n"
    app = _write_tree(
        tmp_path / "app",
        {
            "python_lib/common.py": common_src,
            CB_REL: (
                "import python_lib.common\n"
                "def run(): return python_lib.common.x()\n"
            ),
        },
    )
    bundle_python_lib(app)
    ns: Any = {}
    exec((app / CB_REL).read_text(encoding="utf-8"), ns)
    ns["run"]()
    mod = sys.modules["python_lib.common"]
    assert mod.__loader__ is not None
    assert mod.__loader__.get_source("python_lib.common") == common_src
    assert mod.__file__ is not None
    assert linecache.getlines(mod.__file__, mod.__dict__) == [common_src]


def test_ascii_encoding_cookie_with_non_ascii_python_lib_executes(
    tmp_path: Path,
) -> None:
    ep_ascii = (
        "# -*- coding: ascii -*-\n"
        "import python_lib.branding\n"
        "print(python_lib.branding.LABEL)\n"
    )
    app = _write_tree(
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


def _run_callback_batch(
    barrier: threading.Barrier,
    pairs: tuple[tuple[str, int], ...],
    idx: int,
) -> None:
    barrier.wait()
    for step in range(20):
        src, expected = pairs[(idx + step) % len(pairs)]
        ns: Any = {}
        exec(src, ns)
        assert ns["run"]() == expected


@pytest.mark.usefixtures("isolated_python_lib")
def test_concurrent_bundled_callbacks_preserve_meta_path_without_duplicates(
    tmp_path: Path,
) -> None:
    src_a, src_b = _bundle_sibling_callbacks(tmp_path)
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


def _pause_finder_on_module(
    finder: Any, target: str
) -> tuple[threading.Event, threading.Event]:
    orig_exec = finder.exec_module
    entered = threading.Event()
    release = threading.Event()

    def paused_exec(module: Any) -> None:
        if module.__name__ == target:
            entered.set()
            assert release.wait(timeout=5.0)
        orig_exec(module)

    finder.exec_module = paused_exec
    return entered, release


@pytest.mark.usefixtures("isolated_python_lib")
def test_paused_import_not_evicted_by_concurrent_installer(
    tmp_path: Path,
) -> None:
    """In-flight modules already carry ``_cxas_src`` from ``create_module``.

    Re-running the identical or sibling bundle installer while Thread 1 is
    paused at ``exec_module`` entry (after ``sys.modules`` insertion) must not
    classify the in-flight module as stale or evict it.
    """
    src_a, src_b = _bundle_sibling_callbacks(tmp_path)
    cut_a = src_a.index(BUNDLE_END_MARKER) + len(BUNDLE_END_MARKER)
    installer_a, body_a = src_a[:cut_a] + "\n", src_a[cut_a:]
    cut_b = src_b.index(BUNDLE_END_MARKER) + len(BUNDLE_END_MARKER)
    installer_b = src_b[:cut_b] + "\n"

    # Install cb_a's finder first, then wrap exec_module to pause mid-import.
    exec(installer_a, {})
    finder_a: Any = sys.meta_path[0]
    assert hasattr(finder_a, "_cxas_bundle")
    entered, release = _pause_finder_on_module(finder_a, "python_lib.shared")

    ns_a: Any = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        fut = pool.submit(exec, body_a, ns_a)
        try:
            assert entered.wait(timeout=5.0)
            shared_mod = sys.modules["python_lib.shared"]
            assert not hasattr(shared_mod, "BASE")

            # Re-run identical and sibling installers while Thread 1 is paused.
            exec(installer_a, {})
            exec(installer_b, {})

            assert sys.modules.get("python_lib.shared") is shared_mod
            assert finder_a in sys.meta_path
        finally:
            release.set()
        fut.result(timeout=5.0)

    assert ns_a["run"]() == 11

    ns_b: Any = {}
    exec(src_b, ns_b)
    assert ns_b["run"]() == 12
    assert sys.modules["python_lib.shared"] is shared_mod


@pytest.mark.usefixtures("isolated_python_lib")
def test_none_sentinel_in_sys_modules_detected_as_stale_and_evicted(
    tmp_path: Path,
) -> None:
    app = _write_tree(
        tmp_path / "app",
        {
            "python_lib/common.py": "VAL = 42\n",
            CB_REL: (
                "import python_lib.common\n"
                "def run(): return python_lib.common.VAL\n"
            ),
        },
    )
    bundle_python_lib(app)
    src = (app / CB_REL).read_text(encoding="utf-8")
    shutil.rmtree(app / "python_lib")

    # Negative-cache None entries (including empty-source package root) must be
    # treated as stale and evicted so the bundled import succeeds.
    modules: Any = sys.modules
    modules["python_lib"] = None
    modules["python_lib.common"] = None
    ns: Any = {}
    exec(src, ns)
    assert ns["run"]() == 42


def test_updated_bundle_evicts_stale_and_same_build_pooled_preserves_siblings(
    tmp_path: Path,
) -> None:
    pooled = _write_tree(
        tmp_path / "pooled",
        {
            "python_lib/a.py": "class MarkerA:\n    pass\n",
            "python_lib/b.py": "class MarkerB:\n    pass\n",
            CB_A_REL: (
                "import python_lib.a\n"
                "def marker(): return python_lib.a.MarkerA\n"
            ),
            CB_B_REL: (
                "import python_lib.b\n"
                "def marker(): return python_lib.b.MarkerB\n"
            ),
        },
    )
    bundle_python_lib(pooled)
    shutil.rmtree(pooled / "python_lib")

    consumer = "from .shared import VAL\ndef read(): return VAL\n"
    ep_read = (
        "import python_lib.consumer\n"
        "def run(): return python_lib.consumer.read()\n"
    )
    v1 = _write_tree(
        tmp_path / "v1",
        {
            "python_lib/shared.py": 'VAL = "v1"\n',
            "python_lib/consumer.py": consumer,
            CB_REL: ep_read,
        },
    )
    bundle_python_lib(v1)
    shutil.rmtree(v1 / "python_lib")

    v2 = _write_tree(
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
            os.fspath(pooled / CB_A_REL),
            os.fspath(pooled / CB_B_REL),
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


def test_module_and_package_transition_with_identical_source_evicts_stale(
    tmp_path: Path,
) -> None:
    v1 = _write_tree(
        tmp_path / "v1",
        {
            "python_lib/foo.py": "",
            CB_REL: "import python_lib.foo\n",
        },
    )
    bundle_python_lib(v1)
    shutil.rmtree(v1 / "python_lib")

    v2 = _write_tree(
        tmp_path / "v2",
        {
            "python_lib/foo/__init__.py": "",
            "python_lib/foo/sub.py": 'VAL = "from_pkg_sub"\n',
            CB_REL: (
                "import python_lib.foo.sub\n"
                "def run(): return python_lib.foo.sub.VAL\n"
            ),
        },
    )
    bundle_python_lib(v2)
    shutil.rmtree(v2 / "python_lib")

    paths_json = json.dumps([os.fspath(v1 / CB_REL), os.fspath(v2 / CB_REL)])
    driver = tmp_path / "driver.py"
    driver.write_text(
        "import json, pathlib, sys\n"
        "def _run(path):\n"
        "    ns = {}\n"
        "    exec(pathlib.Path(path).read_text('utf-8'), ns)\n"
        "    return ns\n"
        f"cb_v1, cb_v2 = json.loads({paths_json!r})\n"
        "_run(cb_v1)\n"
        "assert hasattr(sys.modules['python_lib.foo'], '__path__') is False\n"
        "ns_v2 = _run(cb_v2)\n"
        "assert hasattr(sys.modules['python_lib.foo'], '__path__') is True\n"
        "assert ns_v2['run']() == 'from_pkg_sub'\n"
        "_run(cb_v1)\n"
        "assert hasattr(sys.modules['python_lib.foo'], '__path__') is False\n"
        "assert 'python_lib.foo.sub' not in sys.modules\n"
        "print('ok')\n",
        encoding="utf-8",
    )
    assert _run_isolated(driver) == "ok"
