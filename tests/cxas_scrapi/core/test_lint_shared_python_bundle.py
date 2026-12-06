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

"""Tests for lint rule ``C025`` (``shared-python-bundle-integrity``)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from cxas_scrapi.core.python_bundler import (
    BUNDLE_START_MARKER,
    bundle_python_lib,
    verify_shared_python,
)
from cxas_scrapi.utils.linter import (
    Discovery,
    LintConfig,
    LintReport,
    Severity,
    build_context,
    build_registry,
    run_rules,
)

CB_REL = "agents/root/before_model_callbacks/cb_1/python_code.py"
TOOL_REL = "tools/t1/python_function/python_code.py"
CB_SRC = (
    "from python_lib.helpers import greet\n"
    "def before_model_callback(callback_context, llm_request):\n"
    "    return greet()\n"
)
HELPERS_SRC = "def greet(): return 'hi'\n"


def _write(root: Path, files: dict[str, str | dict[str, Any]]) -> Path:
    for rel, body in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        text = json.dumps(body) if isinstance(body, dict) else body
        path.write_text(text, encoding="utf-8")
    return root


def _make_app(root: Path, **extra: str | dict[str, Any]) -> Path:
    return _write(
        root,
        {
            "app.json": {"displayName": "app", "rootAgent": "root"},
            "agents/root/root.json": {
                "displayName": "root",
                "tools": ["end_session"],
            },
            "agents/root/instruction.txt": "<role>Assistant</role>\n",
            **extra,
        },
    )


def _run_c025(
    app_root: Path,
    *,
    enable_experimental: bool = True,
    monkeypatch: pytest.MonkeyPatch | None = None,
) -> LintReport:
    cfg = LintConfig.load(app_root)
    disc = Discovery(app_root, app_root / "evals")
    ctx = build_context(app_root, cfg, disc)
    report = LintReport()
    prev = os.environ.get("CXAS_EXPERIMENTAL_PROFILES")
    try:
        if enable_experimental:
            os.environ["CXAS_EXPERIMENTAL_PROFILES"] = "1"
        else:
            os.environ.pop("CXAS_EXPERIMENTAL_PROFILES", None)
        run_rules(
            build_registry(), cfg, ctx, disc, report, specific_rules={"C025"}
        )
    finally:
        if prev is None:
            os.environ.pop("CXAS_EXPERIMENTAL_PROFILES", None)
        else:
            os.environ["CXAS_EXPERIMENTAL_PROFILES"] = prev
    return report


def test_bundled_app_is_clean_and_stale_bundle_warns(tmp_path: Path) -> None:
    app = _make_app(
        tmp_path, **{CB_REL: CB_SRC, "python_lib/helpers.py": HELPERS_SRC}
    )
    bundle_python_lib(app)
    assert _run_c025(app).results == []
    assert verify_shared_python(app) == []

    (app / "python_lib/helpers.py").write_text("def greet(): return 'yo'\n")
    rep = _run_c025(app)
    assert [(r.severity, r.file) for r in rep.results] == [
        (Severity.WARNING, CB_REL)
    ]
    assert "stale" in rep.results[0].message

    shutil.rmtree(app / "python_lib")
    assert _run_c025(app).results == []


def test_unbundled_import_warns_with_python_lib_and_errors_without(
    tmp_path: Path,
) -> None:
    app = _make_app(
        tmp_path,
        **{
            TOOL_REL: "import python_lib.helpers\n",
            "python_lib/helpers.py": HELPERS_SRC,
        },
    )
    rep = _run_c025(app)
    assert [(r.severity, r.file, r.line) for r in rep.results] == [
        (Severity.WARNING, TOOL_REL, 1)
    ]
    shutil.rmtree(app / "python_lib")
    rep = _run_c025(app)
    assert [(r.severity, r.file) for r in rep.results] == [
        (Severity.ERROR, TOOL_REL)
    ]
    assert "ModuleNotFoundError" in rep.results[0].message


def test_type_checking_and_optional_imports_are_ignored(tmp_path: Path) -> None:
    app = _make_app(
        tmp_path,
        **{
            CB_REL: (
                "from typing import TYPE_CHECKING\n"
                "if TYPE_CHECKING:\n    import python_lib.types\n"
                "try:\n    import python_lib.extra\nexcept ImportError:\n"
                "    pass\n"
                "def before_model_callback(c, r): return None\n"
            )
        },
    )
    assert _run_c025(app).results == []


def test_bundle_missing_imported_module_errors(tmp_path: Path) -> None:
    app = _make_app(
        tmp_path, **{CB_REL: CB_SRC, "python_lib/helpers.py": HELPERS_SRC}
    )
    bundle_python_lib(app)
    cb = app / CB_REL
    cb.write_text(cb.read_text() + "import python_lib.other\n")
    last_line = len(cb.read_text().splitlines())
    rep = _run_c025(app)
    assert [(r.severity, r.line) for r in rep.results] == [
        (Severity.ERROR, last_line)
    ]
    assert "python_lib.other" in rep.results[0].message


def test_malformed_markers_and_tampered_table_error(tmp_path: Path) -> None:
    app = _make_app(
        tmp_path, **{CB_REL: CB_SRC, "python_lib/helpers.py": HELPERS_SRC}
    )
    bundle_python_lib(app)
    cb = app / CB_REL
    good = cb.read_text()
    cb.write_text(good.replace("_modules = {", "_modules = {1: (", 1))
    assert [r.severity for r in _run_c025(app).results] == [Severity.ERROR]
    cb.write_text(f"{BUNDLE_START_MARKER}\n{CB_SRC}")
    rep = _run_c025(app)
    assert [r.severity for r in rep.results] == [Severity.ERROR]
    assert "Unbalanced" in rep.results[0].message


@pytest.mark.parametrize(
    ("rel", "body", "match"),
    [
        ("python_lib/bad.py", "def broken(:\n", "not valid Python"),
        ("python_lib/ret.py", "return 1\n", "not valid Python"),
    ],
)
def test_python_lib_syntax_errors_reported(
    tmp_path: Path, rel: str, body: str, match: str
) -> None:
    app = _make_app(
        tmp_path, **{CB_REL: CB_SRC, "python_lib/helpers.py": HELPERS_SRC}
    )
    _write(app, {rel: body})
    rep = _run_c025(app)
    assert len(rep.results) == 1
    assert rep.results[0].severity == Severity.ERROR
    assert match in rep.results[0].message


def test_non_utf8_entrypoint_and_symlink_in_python_lib_error(
    tmp_path: Path,
) -> None:
    app = _make_app(tmp_path, **{"python_lib/helpers.py": HELPERS_SRC})
    (app / CB_REL).parent.mkdir(parents=True)
    (app / CB_REL).write_bytes(b"\xff\xfeimport python_lib.helpers\n")
    rep = _run_c025(app)
    assert [r.severity for r in rep.results] == [Severity.ERROR]
    assert "Cannot read" in rep.results[0].message

    (app / CB_REL).write_text(CB_SRC)
    (app / "python_lib/.hidden").mkdir()
    (app / "python_lib/.hidden/bad.py").write_text("def broken(:\n")
    (app / "python_lib/__pycache__").mkdir()
    (app / "python_lib/__pycache__/bad.py").write_text("def broken(:\n")
    assert [r.severity for r in _run_c025(app).results] == [Severity.WARNING]
    os.symlink(tmp_path / "nowhere.py", app / "python_lib/link.py")
    rep = _run_c025(app)
    assert [r.severity for r in rep.results] == [Severity.ERROR]
    assert "Symlinks are not permitted" in rep.results[0].message


def test_cxaslint_severity_override_and_off(tmp_path: Path) -> None:
    app = _make_app(tmp_path, **{TOOL_REL: "import python_lib.missing\n"})
    (app / "cxaslint.yaml").write_text("rules:\n  C025: info\n")
    assert [r.severity for r in _run_c025(app).results] == [Severity.INFO]
    (app / "cxaslint.yaml").write_text("rules:\n  C025: off\n")
    assert _run_c025(app).results == []


def test_gated_behind_experimental_profiles_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _make_app(
        tmp_path,
        **{
            CB_REL: "import python_lib.missing\n",
            "python_lib/broken.py": "return 1\n",
        },
    )
    monkeypatch.delenv("CXAS_EXPERIMENTAL_PROFILES", raising=False)
    assert _run_c025(app, enable_experimental=False).results == []
    cfg = LintConfig.load(app)
    disc = Discovery(app, app / "evals")
    full = LintReport()
    run_rules(build_registry(), cfg, build_context(app, cfg, disc), disc, full)
    assert not any(r.rule_id == "C025" for r in full.results)
    monkeypatch.setenv("CXAS_EXPERIMENTAL_PROFILES", "1")
    rep = _run_c025(app)
    assert len(rep.results) == 1  # python_lib/ load error short-circuits.
    assert "not valid Python" in rep.results[0].message


def test_sample_support_agent_clean_with_c025_registered() -> None:
    repo_root = Path(__file__).resolve().parents[3]
    template_root = (
        repo_root
        / ".agents"
        / "skills"
        / "cxas-agent-foundry"
        / "assets"
        / "project-template"
    )
    cfg = LintConfig()
    discovery = Discovery(template_root / "cxas_app", template_root / "evals")
    ctx = build_context(template_root, cfg, discovery)
    registry = build_registry()
    assert registry.get("C025") is not None
    report = LintReport()
    run_rules(registry, cfg, ctx, discovery, report)
    assert report.errors == []
    assert report.warnings == []


def _run_cli(args: list[str]) -> subprocess.CompletedProcess[str]:
    repo_root = Path(__file__).resolve().parents[3]
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONPATH"] = str(repo_root / "src")
    env["CXAS_EXPERIMENTAL_PROFILES"] = "1"
    return subprocess.run(
        [sys.executable, "-m", "cxas_scrapi.cli.main", *args],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def _lint_json(app_dir: Path) -> tuple[int, list[dict[str, Any]]]:
    r = _run_cli(
        ["lint", "--app-dir", str(app_dir), "--rule", "C025", "--json"]
    )
    return r.returncode, json.loads(r.stdout)


def test_cli_e2e_build_then_lint(tmp_path: Path) -> None:
    core = _make_app(
        tmp_path / "core",
        **{
            CB_REL.replace("root/", "root_agent/"): CB_SRC,
            "python_lib/helpers.py": HELPERS_SRC,
            "app.json": {"displayName": "App", "rootAgent": "root_agent"},
            "agents/root_agent/root_agent.json": {"displayName": "root_agent"},
            "agents/root_agent/instruction.txt": "Hi.\n",
        },
    )
    manifests = _write(
        tmp_path / "manifests",
        {
            "profiles/brand_x/identity.yaml": (
                "profile_id: brand_x\ndisplay_name: Brand X\n"
            ),
            "profiles/brand_x/channel_policy.yaml": (
                "profile_id: brand_x\nchannels:\n  WEB:\n"
                "    supported_modalities: [TEXT]\n"
            ),
            "envs/prod.yaml": "environment: prod\n",
        },
    )
    build_args = ["build", "--core-dir", str(core), "--manifests-dir"]
    build_args += [str(manifests), "--profile", "brand_x", "--channel", "WEB"]
    build_args += ["--env", "prod", "--out"]
    out = tmp_path / "dist"
    r_build = _run_cli([*build_args, str(out)])
    assert r_build.returncode == 0, r_build.stderr
    assert _lint_json(out) == (0, [])
    out_native = tmp_path / "dist_native"
    r_native = _run_cli([*build_args, str(out_native), "--native-python-env"])
    assert r_native.returncode == 0, r_native.stderr
    code, findings = _lint_json(out_native)
    assert (code, [f["severity"] for f in findings]) == (0, ["warning"])
    code, findings = _lint_json(core)
    assert (code, [f["severity"] for f in findings]) == (0, ["warning"])
    shutil.rmtree(core / "python_lib")
    code, findings = _lint_json(core)
    assert (code, [f["severity"] for f in findings]) == (1, ["error"])
