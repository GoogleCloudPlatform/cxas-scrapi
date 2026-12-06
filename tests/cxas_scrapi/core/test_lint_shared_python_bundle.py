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
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from cxas_scrapi.core.python_bundler import (
    BUNDLE_END_MARKER,
    BUNDLE_START_MARKER,
    PythonBundlerError,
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
from tests.cxas_scrapi.cli.cli_helpers import run_cxas_cli

if TYPE_CHECKING:
    import subprocess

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


RunC025 = Callable[..., LintReport]


@pytest.fixture
def run_c025(monkeypatch: pytest.MonkeyPatch) -> RunC025:
    """Run only ``C025`` on an app root, toggling the experimental flag."""

    def _run(app_root: Path, *, enable: bool = True) -> LintReport:
        if enable:
            monkeypatch.setenv("CXAS_EXPERIMENTAL_PROFILES", "1")
        else:
            monkeypatch.delenv("CXAS_EXPERIMENTAL_PROFILES", raising=False)
        cfg = LintConfig.load(app_root)
        disc = Discovery(app_root, app_root / "evals")
        report = LintReport()
        run_rules(
            build_registry(),
            cfg,
            build_context(app_root, cfg, disc),
            disc,
            report,
            specific_rules={"C025"},
        )
        return report

    return _run


def test_bundled_app_is_clean_and_stale_bundle_warns(
    tmp_path: Path, run_c025: RunC025
) -> None:
    app = _make_app(
        tmp_path, **{CB_REL: CB_SRC, "python_lib/helpers.py": HELPERS_SRC}
    )
    bundle_python_lib(app)
    assert run_c025(app).results == []
    assert verify_shared_python(app) == []

    (app / "python_lib/helpers.py").write_text("def greet(): return 'yo'\n")
    rep = run_c025(app)
    assert [(r.severity, r.file) for r in rep.results] == [
        (Severity.WARNING, CB_REL)
    ]
    assert "stale" in rep.results[0].message

    shutil.rmtree(app / "python_lib")
    assert run_c025(app).results == []


def test_unbundled_import_warns_with_python_lib_and_errors_without(
    tmp_path: Path, run_c025: RunC025
) -> None:
    app = _make_app(
        tmp_path,
        **{
            TOOL_REL: "import python_lib.helpers\n",
            "python_lib/helpers.py": HELPERS_SRC,
        },
    )
    rep = run_c025(app)
    assert [(r.severity, r.file, r.line) for r in rep.results] == [
        (Severity.WARNING, TOOL_REL, 1)
    ]
    shutil.rmtree(app / "python_lib")
    rep = run_c025(app)
    assert [(r.severity, r.file) for r in rep.results] == [
        (Severity.ERROR, TOOL_REL)
    ]
    assert "ModuleNotFoundError" in rep.results[0].message


def test_type_checking_and_optional_imports_are_ignored(
    tmp_path: Path, run_c025: RunC025
) -> None:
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
    assert run_c025(app).results == []


def test_bundle_missing_imported_module_errors(
    tmp_path: Path, run_c025: RunC025
) -> None:
    app = _make_app(
        tmp_path, **{CB_REL: CB_SRC, "python_lib/helpers.py": HELPERS_SRC}
    )
    bundle_python_lib(app)
    cb = app / CB_REL
    cb.write_text(cb.read_text() + "import python_lib.other\n")
    last_line = len(cb.read_text().splitlines())
    rep = run_c025(app)
    assert [(r.severity, r.line) for r in rep.results] == [
        (Severity.ERROR, last_line)
    ]
    assert "python_lib.other" in rep.results[0].message


@pytest.mark.parametrize("keep_python_lib", [True, False])
def test_bundle_missing_submodule_imported_as_member_errors(
    tmp_path: Path, keep_python_lib: bool, run_c025: RunC025
) -> None:
    """``from python_lib import other`` names a submodule absent from the bundle.

    The bundle block only ships ``python_lib`` and ``python_lib.helpers``, so
    the CES runtime raises ``ModuleNotFoundError`` for ``python_lib.other``.
    C025 must report this like the dotted ``import python_lib.other`` form.
    """
    app = _make_app(
        tmp_path,
        **{
            CB_REL: CB_SRC,
            "python_lib/helpers.py": HELPERS_SRC,
            "python_lib/other.py": "def other(): return 'other'\n",
        },
    )
    bundle_python_lib(app)
    cb = app / CB_REL
    cb.write_text(cb.read_text() + "from python_lib import other\n")
    last_line = len(cb.read_text().splitlines())
    if not keep_python_lib:
        shutil.rmtree(app / "python_lib")
    rep = run_c025(app)
    assert [(r.severity, r.line) for r in rep.results] == [
        (Severity.ERROR, last_line)
    ]
    assert "python_lib.other" in rep.results[0].message


@pytest.mark.parametrize("keep_python_lib", [True, False])
def test_bundle_missing_transitive_module_errors(
    tmp_path: Path, keep_python_lib: bool, run_c025: RunC025
) -> None:
    """A bundle lacking a module imported by a bundled module is reported."""
    app = _make_app(
        tmp_path,
        **{
            CB_REL: "import python_lib.a\n",
            "python_lib/a.py": "import python_lib.b\n",
            "python_lib/b.py": "X = 1\n",
        },
    )
    bundle_python_lib(app)
    cb = app / CB_REL
    lines = cb.read_text().splitlines(keepends=True)
    cb.write_text("".join(ln for ln in lines if "'python_lib.b'" not in ln))
    if not keep_python_lib:
        shutil.rmtree(app / "python_lib")
    rep = run_c025(app)
    assert [r.severity for r in rep.results] == [Severity.ERROR]
    assert "python_lib.b" in rep.results[0].message


def test_malformed_markers_and_tampered_table_error(
    tmp_path: Path, run_c025: RunC025
) -> None:
    app = _make_app(
        tmp_path, **{CB_REL: CB_SRC, "python_lib/helpers.py": HELPERS_SRC}
    )
    bundle_python_lib(app)
    cb = app / CB_REL
    good = cb.read_text()
    cb.write_text(good.replace("_modules = {", "_modules = {1: (", 1))
    assert [r.severity for r in run_c025(app).results] == [Severity.ERROR]
    cb.write_text(f"{BUNDLE_START_MARKER}\n{CB_SRC}")
    rep = run_c025(app)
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
    tmp_path: Path, rel: str, body: str, match: str, run_c025: RunC025
) -> None:
    app = _make_app(
        tmp_path, **{CB_REL: CB_SRC, "python_lib/helpers.py": HELPERS_SRC}
    )
    _write(app, {rel: body})
    rep = run_c025(app)
    assert len(rep.results) == 1
    assert rep.results[0].severity == Severity.ERROR
    assert match in rep.results[0].message


def test_non_utf8_entrypoint_and_symlink_in_python_lib_error(
    tmp_path: Path, run_c025: RunC025
) -> None:
    app = _make_app(tmp_path, **{"python_lib/helpers.py": HELPERS_SRC})
    (app / CB_REL).parent.mkdir(parents=True)
    (app / CB_REL).write_bytes(b"\xff\xfeimport python_lib.helpers\n")
    rep = run_c025(app)
    assert [r.severity for r in rep.results] == [Severity.ERROR]
    assert "Cannot read" in rep.results[0].message

    (app / CB_REL).write_text(CB_SRC)
    (app / "python_lib/.hidden").mkdir()
    (app / "python_lib/.hidden/bad.py").write_text("def broken(:\n")
    (app / "python_lib/__pycache__").mkdir()
    (app / "python_lib/__pycache__/bad.py").write_text("def broken(:\n")
    assert [r.severity for r in run_c025(app).results] == [Severity.WARNING]
    os.symlink(tmp_path / "nowhere.py", app / "python_lib/link.py")
    rep = run_c025(app)
    assert [r.severity for r in rep.results] == [Severity.ERROR]
    assert "Symlinks are not permitted" in rep.results[0].message


def test_broken_symlink_at_python_lib_rejected(
    tmp_path: Path, run_c025: RunC025
) -> None:
    app = _make_app(tmp_path, **{CB_REL: CB_SRC})
    os.symlink(tmp_path / "nonexistent_dir", app / "python_lib")
    rep = run_c025(app)
    assert [r.severity for r in rep.results] == [Severity.ERROR]
    assert "Symlinks are not permitted" in rep.results[0].message


def test_native_python_env_with_python_env_files_passes_and_validates(
    tmp_path: Path, run_c025: RunC025
) -> None:
    app = _make_app(
        tmp_path / "native_with_lib",
        **{
            CB_REL: CB_SRC,
            "python_lib/helpers.py": HELPERS_SRC,
            "pythonEnvFiles/requirements.txt": "",
        },
    )
    bundle_python_lib(app, native_python_env=True)
    # Without build manifest, local python_lib/ without bundle still warns.
    assert [r.severity for r in run_c025(app).results] == [Severity.WARNING]

    # With pythonEnvFiles/ and no python_lib/, C025 accepts native env layout.
    shutil.rmtree(app / "python_lib")
    assert run_c025(app).results == []

    # Without pythonEnvFiles/ and without python_lib/, C025 errors.
    shutil.rmtree(app / "pythonEnvFiles")
    assert [r.severity for r in run_c025(app).results] == [Severity.ERROR]


def test_cxaslint_severity_override_and_off(
    tmp_path: Path, run_c025: RunC025
) -> None:
    app = _make_app(tmp_path, **{TOOL_REL: "import python_lib.missing\n"})
    (app / "cxaslint.yaml").write_text("rules:\n  C025: info\n")
    assert [r.severity for r in run_c025(app).results] == [Severity.INFO]
    (app / "cxaslint.yaml").write_text("rules:\n  C025: off\n")
    assert run_c025(app).results == []


def test_gated_behind_experimental_profiles_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, run_c025: RunC025
) -> None:
    app = _make_app(
        tmp_path,
        **{
            CB_REL: "import python_lib.missing\n",
            "python_lib/broken.py": "return 1\n",
        },
    )
    monkeypatch.delenv("CXAS_EXPERIMENTAL_PROFILES", raising=False)
    assert run_c025(app, enable=False).results == []
    cfg = LintConfig.load(app)
    disc = Discovery(app, app / "evals")
    full = LintReport()
    run_rules(build_registry(), cfg, build_context(app, cfg, disc), disc, full)
    assert not any(r.rule_id == "C025" for r in full.results)
    monkeypatch.setenv("CXAS_EXPERIMENTAL_PROFILES", "1")
    rep = run_c025(app)
    assert len(rep.results) == 1  # python_lib/ load error short-circuits.
    assert "not valid Python" in rep.results[0].message


def test_sample_support_agent_clean_with_c025_registered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CXAS_EXPERIMENTAL_PROFILES", "1")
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


def _cli(args: list[str]) -> subprocess.CompletedProcess[str]:
    return run_cxas_cli(args, env={"CXAS_EXPERIMENTAL_PROFILES": "1"})


def _lint_json(app_dir: Path) -> tuple[int, list[dict[str, Any]]]:
    r = _cli(["lint", "--app-dir", str(app_dir), "--rule", "C025", "--json"])
    return r.returncode, json.loads(r.stdout)


def test_cli_e2e_build_then_lint(tmp_path: Path) -> None:
    core = _make_app(
        tmp_path / "core",
        **{
            CB_REL.replace("root/", "root_agent/"): CB_SRC,
            "python_lib/helpers.py": HELPERS_SRC,
            "pythonEnvFiles/requirements.txt": "",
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
        },
    )
    _write(tmp_path, {"envs/prod/config.yaml": "description: prod\n"})
    build_args = ["build", "--core-dir", str(core), "--manifests-dir"]
    build_args += [str(manifests), "--profile", "brand_x", "--channel", "WEB"]
    build_args += ["--env", "prod", "--out"]
    out = tmp_path / "dist"
    r_build = _cli([*build_args, str(out)])
    assert r_build.returncode == 0, r_build.stderr
    assert _lint_json(out) == (0, [])
    out_native = tmp_path / "dist_native"
    r_native = _cli([*build_args, str(out_native), "--native-python-env"])
    assert r_native.returncode == 0, r_native.stderr
    assert _lint_json(out_native) == (0, [])
    # Missing import in native-python-env app with python_lib/ still errors.
    native_cb = out_native / CB_REL.replace("root/", "root_agent/")
    orig_cb = native_cb.read_text()
    native_cb.write_text("import python_lib.missing\n")
    code, findings = _lint_json(out_native)
    assert (code, [f["severity"] for f in findings]) == (1, ["error"])
    native_cb.write_text(orig_cb)
    # Built native-python-env app shipping pythonEnvFiles/ without python_lib/.
    shutil.rmtree(out_native / "python_lib")
    assert _lint_json(out_native) == (0, [])
    # Source core dir (no build manifest) with python_lib/ still warns.
    code, findings = _lint_json(core)
    assert (code, [f["severity"] for f in findings]) == (0, ["warning"])
    shutil.rmtree(core / "python_lib")
    shutil.rmtree(core / "pythonEnvFiles")
    code, findings = _lint_json(core)
    assert (code, [f["severity"] for f in findings]) == (1, ["error"])


def test_verify_shared_python_and_c025_handle_relative_and_symlinked_app_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, run_c025: RunC025
) -> None:
    """Relative and symlinked ``app_dir`` paths resolve without ``ValueError``."""
    real_app = _make_app(
        tmp_path / "real_app",
        **{
            "agents/root/root.json": {
                "displayName": "root",
                "tools": ["end_session"],
                "beforeModelCallbacks": [{"pythonCode": CB_REL}],
            },
            CB_REL: CB_SRC,
            "python_lib/helpers.py": HELPERS_SRC,
        },
    )
    bundle_python_lib(real_app)

    monkeypatch.chdir(tmp_path)
    rel_app = Path("real_app")
    assert verify_shared_python(rel_app) == []
    assert run_c025(rel_app).results == []

    link_app = tmp_path / "app_link"
    link_app.symlink_to(real_app)
    assert verify_shared_python(link_app) == []
    assert run_c025(link_app).results == []


def test_bundle_missing_parent_package_errors(
    tmp_path: Path, run_c025: RunC025
) -> None:
    """Embedded bundle with ``python_lib.a.b`` but no ``python_lib.a`` errors."""
    app = _make_app(
        tmp_path,
        **{
            CB_REL: "import python_lib.a.b\n",
            "python_lib/a/__init__.py": "",
            "python_lib/a/b.py": "X = 1\n",
        },
    )
    bundle_python_lib(app)
    cb = app / CB_REL
    lines = cb.read_text(encoding="utf-8").splitlines(keepends=True)
    cb.write_text(
        "".join(ln for ln in lines if "'python_lib.a':" not in ln),
        encoding="utf-8",
    )
    shutil.rmtree(app / "python_lib")

    issues = verify_shared_python(app)
    assert [i.severity for i in issues] == ["error"]
    assert "python_lib.a.b" in issues[0].message

    rep = run_c025(app)
    assert [r.severity for r in rep.results] == [Severity.ERROR]
    assert "python_lib.a.b" in rep.results[0].message


def test_bundle_python_lib_processes_marker_only_entrypoint_without_python_lib(
    tmp_path: Path,
) -> None:
    """Entrypoints with bundle markers are processed even without ``python_lib``."""
    app_bad = _make_app(
        tmp_path / "bad_marker",
        **{
            CB_REL: (
                f"{BUNDLE_START_MARKER}\n"
                "def before_model_callback(c, r): return None\n"
            )
        },
    )
    with pytest.raises(PythonBundlerError, match="Unbalanced"):
        bundle_python_lib(app_bad)

    app_strip = _make_app(
        tmp_path / "strip_marker",
        **{
            CB_REL: (
                f"{BUNDLE_START_MARKER}\n"
                "_modules = {}\n"
                f"{BUNDLE_END_MARKER}\n"
                "def before_model_callback(c, r): return None\n"
            )
        },
    )
    bundle_python_lib(app_strip, native_python_env=True)
    content = (app_strip / CB_REL).read_text(encoding="utf-8")
    assert BUNDLE_START_MARKER not in content
    assert BUNDLE_END_MARKER not in content
    assert "def before_model_callback" in content
