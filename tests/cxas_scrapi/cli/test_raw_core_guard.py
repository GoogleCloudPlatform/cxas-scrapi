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

"""Unit tests for ``cxas_scrapi.cli.raw_core_guard``."""

from __future__ import annotations

import importlib
import sys
from typing import TYPE_CHECKING

import pytest

from cxas_scrapi.cli import raw_core_guard as rcg
from cxas_scrapi.core.contracts import BUILD_MARKER_FILE
from tests.cxas_scrapi.cli import cli_helpers as ch

if TYPE_CHECKING:
    from pathlib import Path

_IGN = (".git", "__pycache__", ".venv", "node_modules", "docs", "tests", "src")


def test_sibling_manifests_marker_symlink_and_force(tmp_path: Path) -> None:
    core = ch.make_raw_core_dir(tmp_path)
    reasons = rcg.detect_raw_core_source(core)
    assert (len(reasons), "manifests/profiles/" in reasons[0]) == (1, True)
    with pytest.raises(rcg.RawCoreDirError) as exc:
        rcg.guard_raw_core_dir(core, command="cxas push")
    msg = str(exc.value)
    toks = ("cxas push", BUILD_MARKER_FILE, "manifests/profiles/", "cxas build")
    assert all(t in msg for t in (*toks, "--force"))
    (core / "global_instruction.txt").write_text("@@profile.display_name@@")
    rcg.guard_raw_core_dir(core, command="cxas workspace up", force=True)
    real, mk = tmp_path / "real_marker", core / BUILD_MARKER_FILE
    real.write_text("compiled\n", "utf-8")
    mk.symlink_to(real)
    with pytest.raises(rcg.RawCoreDirError):
        rcg.guard_raw_core_dir(core, command="cxas push")
    mk.unlink()
    mk.write_text("compiled\n", "utf-8")
    assert rcg.detect_raw_core_source(core) == []
    rcg.guard_raw_core_dir(core, command="cxas push")


def test_triggers_on_unresolved_tokens_and_tags(tmp_path: Path) -> None:
    cases = (
        ("@@profile.display_name@@", "cxas watch"),
        ("{@startChannel_DIGITAL_APP}", "cxas push --patch"),
        ("{@endChannel_DIGITAL_APP}", "cxas push --patch"),
        ("{@startModality_Voice}", "cxas push --patch"),
        ("{@endModality_Voice}", "cxas push --patch"),
    )
    for i, (marker, cmd) in enumerate(cases):
        app = tmp_path / f"app{i}"
        inst = app / "agents/support/instruction.txt"
        inst.parent.mkdir(parents=True)
        inst.write_text(f"Prompt\n{marker}\nTail", "utf-8")
        reasons = rcg.detect_raw_core_source(app)
        exp = f"agents/support/instruction.txt ({marker})"
        assert (len(reasons), exp in reasons[0]) == (1, True)
        with pytest.raises(rcg.RawCoreDirError, match="cxas build"):
            rcg.guard_raw_core_dir(app, command=cmd)


def test_clean_nonexistent_ignored_and_sample_cap(tmp_path: Path) -> None:
    plain = tmp_path / "f.txt"
    plain.write_text("@@profile.display_name@@", "utf-8")
    for p in (tmp_path / "missing", plain):
        assert rcg.detect_raw_core_source(p) == []
        rcg.guard_raw_core_dir(p, command="cxas push")
    app, out = tmp_path / "clean", tmp_path / "outside.txt"
    inst = app / "agents/billing/instruction.txt"
    inst.parent.mkdir(parents=True)
    inst.write_text("Call {@TOOL: lookup_faq} or {@AGENT: billing}.", "utf-8")
    (app / "app.json").write_text('{"displayName": "N"}', "utf-8")
    for d in _IGN:
        p = app / d / "ignored.md"
        p.parent.mkdir(parents=True)
        p.write_text("@@profile.ignored@@", "utf-8")
    (app / "blob.bin").write_bytes(b"@@profile.binary@@")
    (app / "huge.txt").write_text("x" * 1_048_600 + "@@profile.huge@@", "utf-8")
    out.write_text("@@profile.symlinked@@", "utf-8")
    (app / "linked.txt").symlink_to(out)
    assert rcg.detect_raw_core_source(app) == []
    nested = app / "tools/my_tool/src/handler.py"
    nested.parent.mkdir(parents=True)
    nested.write_text('URL = "@@env.api_url@@"\n', "utf-8")
    hit = rcg.detect_raw_core_source(app)[0]
    assert "tools/my_tool/src/handler.py (@@env.api_url@@)" in hit
    many = tmp_path / "many"
    many.mkdir()
    toks = " ".join(f"@@profile.t{i}@@" for i in range(1, 5))
    (many / "a.txt").write_text(toks, "utf-8")
    r = rcg.detect_raw_core_source(many)[0]
    assert all(f"@@profile.t{i}@@" in r for i in (1, 2, 3))
    assert "@@profile.t4@@" not in r


def test_enforce_exits_and_imports_zero_build_modules(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ch.clear_build_modules(monkeypatch)
    mod_name = "cxas_scrapi.cli.raw_core_guard"
    monkeypatch.delitem(sys.modules, mod_name, raising=False)
    mod = importlib.import_module(mod_name)
    assert ch.loaded_build_modules() == []
    core = ch.make_raw_core_dir(tmp_path)
    with pytest.raises(SystemExit) as exc:
        rcg.enforce_raw_core_guard(core, command="cxas watch")
    err = capsys.readouterr().err
    toks = ("Error:", "cxas watch", "cxas build", "--force")
    assert (exc.value.code, all(t in err for t in toks)) == (1, True)
    assert mod.detect_raw_core_source(core)
    assert ch.loaded_build_modules() == []
