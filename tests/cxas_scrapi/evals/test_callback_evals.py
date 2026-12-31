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


"""Unit tests for the CallbackEvals testing utility."""

import os
import sys
import types
import typing
from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from cxas_scrapi.evals.callback_evals import CallbackEvals


def test_run_callback_tests_no_files(tmp_path: typing.Any) -> None:
    utils = CallbackEvals()
    result = utils.test_all_callbacks_in_app_dir(app_dir=str(tmp_path))
    assert isinstance(result, pd.DataFrame)
    assert len(result) == 0
    assert list(result.columns) == [
        "agent_name",
        "callback_type",
        "test_name",
        "status",
        "error_message",
    ]


def test_run_callback_tests_missing_python_code(tmp_path: typing.Any) -> None:
    utils = CallbackEvals()

    agent_dir = tmp_path / "agents" / "agentA" / "my_callbacks" / "cb1"
    agent_dir.mkdir(parents=True)
    test_file = agent_dir / "test.py"
    test_file.write_text("def test_dummy(): pass")

    result = utils.test_all_callbacks_in_app_dir(app_dir=str(tmp_path))
    assert isinstance(result, pd.DataFrame)
    assert len(result) == 0


def test_run_callback_tests_success(tmp_path: typing.Any) -> None:
    utils = CallbackEvals()

    agent_dir = tmp_path / "agents" / "agentA" / "my_callbacks" / "cb1"
    agent_dir.mkdir(parents=True)
    test_file = agent_dir / "test.py"
    test_file.write_text("""def test_dummy():
        assert True
""")

    python_code_file = agent_dir / "python_code.py"
    python_code_file.write_text("def my_func(): pass\n")

    result = utils.test_all_callbacks_in_app_dir(app_dir=str(tmp_path))
    assert isinstance(result, pd.DataFrame)
    assert len(result) == 1
    assert result.iloc[0]["status"] == "PASSED"
    assert result.iloc[0]["test_name"] == "test_dummy"
    assert result.iloc[0]["agent_name"] == "agentA"
    assert result.iloc[0]["callback_type"] == "my_callbacks"


def test_run_callback_tests_failure(tmp_path: typing.Any) -> None:
    utils = CallbackEvals()

    agent_dir = tmp_path / "agents" / "agentA" / "my_callbacks" / "cb1"
    agent_dir.mkdir(parents=True)
    test_file = agent_dir / "test.py"
    test_file.write_text("""def test_dummy_fail():
        assert False, 'Failed purposely'
""")

    python_code_file = agent_dir / "python_code.py"
    python_code_file.write_text("def my_func(): pass\n")

    result = utils.test_all_callbacks_in_app_dir(app_dir=str(tmp_path))
    assert isinstance(result, pd.DataFrame)
    assert len(result) == 1
    assert result.iloc[0]["status"] == "FAILED"
    assert result.iloc[0]["test_name"] == "test_dummy_fail"
    assert result.iloc[0]["agent_name"] == "agentA"
    assert result.iloc[0]["callback_type"] == "my_callbacks"


def test_test_single_callback_for_agent(tmp_path: typing.Any) -> None:
    utils = CallbackEvals()

    test_file = tmp_path / "test_cb.py"
    test_file.write_text("""def test_dummy():
        assert True
""")

    mock_callback = MagicMock()
    mock_callback.python_code = "def my_func(): pass\n"

    # Create mock agent
    mock_agent = MagicMock()
    # Mock the field the user is accessing in their if/elif structure
    mock_agent.before_model_callbacks = [mock_callback]

    with patch("cxas_scrapi.evals.callback_evals.Agents") as MockAgents:
        mock_client = MockAgents.return_value
        mock_client.get_agents_map.return_value = {
            "agentA": "projects/P/locations/L/apps/A/agents/agentA"
        }
        mock_client.get_agent.return_value = mock_agent

        result = utils.test_single_callback_for_agent(
            app_name="projects/P/locations/L/apps/A",
            agent_name="agentA",
            callback_type="before_model_callback",
            test_file_path=str(test_file),
        )

    assert isinstance(result, pd.DataFrame)
    assert len(result) == 1
    assert result.iloc[0]["status"] == "PASSED"
    assert result.iloc[0]["test_name"] == "test_dummy"
    assert result.iloc[0]["agent_name"] == "agentA"
    assert result.iloc[0]["callback_type"] == "before_model_callback"


def test_run_python_unit_tests_in_dir_discovers_and_filters(
    tmp_path: typing.Any,
) -> None:
    tool_tests_dir = tmp_path / "tool_tests"
    tool_tests_dir.mkdir()
    t1 = tool_tests_dir / "test_lookup_tool.py"
    t1.write_text(
        "def test_ok():\n    assert 1 + 1 == 2\n\n"
        "def test_bad():\n    assert 1 == 2, 'mismatch'\n",
        encoding="utf-8",
    )
    t2 = tool_tests_dir / "test_excluded_tool.py"
    t2.write_text("def test_skip():\n    assert True\n", encoding="utf-8")

    evals = CallbackEvals()
    df = evals.run_python_unit_tests_in_dir(
        str(tool_tests_dir),
        filter_files=["lookup"],
        exclude_files=["excluded"],
    )
    assert isinstance(df, pd.DataFrame)
    assert len(df) == 2
    by_name = {row["test_name"]: row for _, row in df.iterrows()}
    assert by_name["test_ok"]["status"] == "PASSED"
    assert by_name["test_ok"]["agent_name"] == "test_lookup_tool"
    assert by_name["test_ok"]["callback_type"] == "tool_unit_test"
    assert by_name["test_bad"]["status"] == "FAILED"
    assert "mismatch" in by_name["test_bad"]["error_message"]


def _mk_cb(
    d: Path, pfx: str = "hello", lib: bool = True, cb: str = "", tst: str = ""
) -> tuple[Path, Path]:
    if lib:
        ld = d / "python_lib"
        ld.mkdir(parents=True, exist_ok=True)
        (ld / "__init__.py").write_text("", "utf-8")
        (ld / "helpers.py").write_text(f'def greet(n): return "{pfx} " + n\n')
    cbd = d / "agents/agentA/before_model_callbacks/cb1"
    cbd.mkdir(parents=True, exist_ok=True)
    cp, tp = cbd / "python_code.py", cbd / "test.py"
    def_cb = (
        "from python_lib.helpers import greet\ndef run_cb(n): return greet(n)\n"
    )
    def_t = f'from python_code import run_cb\ndef test_g(): assert run_cb("world") == "{pfx} world"\n'
    cp.write_text(cb or def_cb, "utf-8")
    tp.write_text(tst or def_t, "utf-8")
    return cp, tp


def test_raw_core_python_lib_import_isolation_and_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    core = tmp_path / "core"
    cp, tp = _mk_cb(core)
    abs_core, orig_path, ev = (
        os.path.abspath(str(core)),
        sys.path.copy(),
        CallbackEvals(),
    )

    def _run_dir(d: Path | str) -> str:
        return str(
            ev.test_all_callbacks_in_app_dir(app_dir=str(d)).iloc[0]["status"]
        )

    def _run_one(c: Path, t: Path, d: Path) -> list[dict[str, typing.Any]]:
        a = (
            c.read_text(),
            t.read_text(),
            str(t),
            "agentA",
            "before_model_callbacks",
        )
        return ev._run_test(*a, app_dir=d)

    assert (_run_dir(core), abs_core in sys.path) == ("PASSED", False)
    assert not any(m.partition(".")[0] == "python_lib" for m in sys.modules)
    monkeypatch.chdir(tmp_path)
    assert _run_dir("core") == "PASSED"
    assert (_run_one(cp, tp, core)[0]["status"], abs_core in sys.path) == (
        "PASSED",
        False,
    )
    bad = tmp_path / "bad"
    bad_t = 'from python_code import run_cb\ndef test_f(): assert run_cb("w") == "x"\n'
    bcp, btp = _mk_cb(bad, tst=bad_t)
    assert (_run_dir(bad), sys.path, "python_lib" in sys.modules) == (
        "FAILED",
        orig_path,
        False,
    )
    stale_pkg = types.ModuleType("python_lib")
    stale_mod: typing.Any = types.ModuleType("python_lib.helpers")
    stale_mod.greet = lambda _: "stale"
    monkeypatch.setitem(sys.modules, "python_lib", stale_pkg)
    monkeypatch.setitem(sys.modules, "python_lib.helpers", stale_mod)
    for name, pfx in (("core_a", "from_a"), ("core_b", "from_b")):
        c = tmp_path / name
        _mk_cb(c, pfx)
        assert _run_dir(c) == "PASSED"
        assert sys.modules["python_lib"] is stale_pkg
        assert sys.modules["python_lib.helpers"] is stale_mod
        assert os.path.abspath(str(c)) not in sys.path
    plain = tmp_path / "plain"
    abs_p = os.path.abspath(str(plain))
    pt = f"import sys\nfrom python_code import noop\ndef test_p(): assert noop() and {abs_p!r} not in sys.path\n"
    _mk_cb(plain, lib=False, cb="def noop(): return True\n", tst=pt)
    assert _run_dir(plain) == "PASSED"
    abs_bad = os.path.abspath(str(bad))

    def _boom(*_a: typing.Any, **_kw: typing.Any) -> int:
        assert (sys.path[1], "python_lib" in sys.modules) == (abs_bad, False)
        raise RuntimeError("pytest crashed")

    monkeypatch.setattr(pytest, "main", _boom)
    with pytest.raises(RuntimeError, match="pytest crashed"):
        _run_one(bcp, btp, bad)
    assert (sys.path, sys.modules.get("python_lib")) == (orig_path, stale_pkg)
