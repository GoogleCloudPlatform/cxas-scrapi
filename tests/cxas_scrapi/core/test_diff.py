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

"""Offline unit tests for cxas_scrapi.core.diff."""

from __future__ import annotations

import io
import json
import subprocess
import types
import zipfile
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest
import yaml

from cxas_scrapi.core.diff import (
    CES_APP_ROOT_DIRS,
    CES_APP_ROOT_FILES,
    CES_UUID_RESOURCE_RE,
    EVAL_TOP_DIRS,
    UUID_RE,
    AppDiffer,
    DiffError,
    DriftReport,
    FileDiff,
    SymbolDiff,
    describe_local_source,
    detect_app_manifest,
    diff_file_symbols,
    diff_python_symbols,
    export_remote_app,
    stage_local_app,
)

if TYPE_CHECKING:
    from pathlib import Path


def _j(obj: Any, **kwargs: Any) -> str:
    return json.dumps(obj, **kwargs) + "\n"


def _write_files(root: Path, files: dict[str, str | bytes]) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content, encoding="utf-8")
    return root


def _make_zip_bytes(entries: dict[str, str | bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, content in entries.items():
            zf.writestr(name, content)
    return buf.getvalue()


def _mock_export_apps(zip_bytes: bytes) -> MagicMock:
    apps = MagicMock()
    op = MagicMock()
    op.result.return_value = types.SimpleNamespace(app_content=zip_bytes)
    apps.export_app.return_value = op
    return apps


def _make_minimal_json_app(
    root: Path, *, extra_files: dict[str, str | bytes] | None = None
) -> Path:
    files: dict[str, str | bytes] = {
        "app.json": _j({"displayName": "SupportBot", "rootAgent": "root"}),
        "global_instruction.txt": "Always be helpful and concise.\n",
        "agents/root/root.json": _j(
            {
                "displayName": "root",
                "instruction": "agents/root/instruction.txt",
            }
        ),
        "agents/root/instruction.txt": "Greet the caller politely.\n",
    }
    if extra_files:
        files.update(extra_files)
    return _write_files(root, files)


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def test_constants_and_dataclasses() -> None:
    """Core constants and dataclass serialization follow contract."""
    assert {"app.json", "app.yaml"} <= CES_APP_ROOT_FILES
    assert "pythonEnvFiles" in CES_APP_ROOT_DIRS
    assert ".github" not in CES_APP_ROOT_DIRS
    assert {
        "evaluations",
        "evaluationDatasets",
        "evaluationExpectations",
    } == EVAL_TOP_DIRS

    sym = SymbolDiff("handle_request()", "func", "modified", 2, 1, 40, 12)
    fd = FileDiff(
        path="tools/helper/python_function/python_code.py",
        status="modified",
        lines_added=2,
        lines_removed=1,
        chars_added=40,
        chars_removed=12,
        symbols=[sym],
        diff_lines=["--- remote/a.py", "+++ local/a.py", "-x = 1", "+x = 2"],
    )
    report = DriftReport(
        local_source="working tree (main @ abc1234)",
        app_manifest_rel="SupportBot/app.json",
        remote_app="projects/p/locations/us/apps/a",
        remote_display_name="SupportBot",
        remote_version=None,
        export_format="JSON",
        modified=[fd],
    )
    assert report.has_drift is True

    concise = report.to_dict(verbose=False)
    assert concise["has_drift"] is True
    assert concise["summary"]["modified"] == 1
    assert "diff" not in concise["modified"][0]
    assert concise["modified"][0]["symbols"][0]["name"] == "handle_request()"
    assert "-x = 1" in report.to_dict(verbose=True)["modified"][0]["diff"]

    clean = DriftReport("local", "app.json", None, None, None, "JSON")
    assert clean.has_drift is False


def test_detect_app_manifest_direct_nested_and_errors(tmp_path: Path) -> None:
    """detect_app_manifest resolves direct, single child, and errors."""
    cases = [
        ("direct_json", {"app.json": "{}"}, ("app.json", "JSON")),
        ("direct_yaml", {"app.yaml": "displayName: D\n"}, ("app.yaml", "YAML")),
        (
            "both",
            {"app.json": "{}", "app.yaml": "displayName: D\n"},
            ("app.json", "JSON"),
        ),
        (
            "repo",
            {
                ".git/HEAD": "ref: refs/heads/main\n",
                "tests/app.json": "{}",
                "SupportBot/app.json": "{}",
            },
            ("SupportBot/app.json", "JSON"),
        ),
    ]
    for name, files, (exp_rel, exp_fmt) in cases:
        rel, fmt = detect_app_manifest(_write_files(tmp_path / name, files))
        assert (rel.as_posix(), fmt) == (exp_rel, exp_fmt)

    multi = _write_files(
        tmp_path / "multi", {"AppA/app.json": "{}", "AppB/app.yaml": "a: 1\n"}
    )
    with pytest.raises(DiffError, match="AppA"):
        detect_app_manifest(multi)

    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(DiffError):
        detect_app_manifest(empty)
    with pytest.raises(DiffError):
        detect_app_manifest(tmp_path / "does_not_exist")


def test_json_canonicalization_zero_drift_and_real_diff(tmp_path: Path) -> None:
    """Protobuf whitespace and key order produce zero drift; real edits fail."""
    remote = _write_files(
        tmp_path / "remote",
        {
            "app.json": (
                '{\n  "rootAgent": "root",\n  "displayName": "SupportBot",\n'
                '  "modelSettings": {\n  },\n'
                '  "guardrails": [{\n    "a": 1,\n    "b": 2\n  }]\n}'
            )
        },
    )
    base = {
        "displayName": "SupportBot",
        "guardrails": [{"b": 2, "a": 1}],
        "modelSettings": {},
        "rootAgent": "root",
    }
    local = _write_files(tmp_path / "local", {"app.json": json.dumps(base)})

    differ = AppDiffer()
    assert differ.diff_directories(local, remote).has_drift is False

    (local / "app.json").write_text(
        json.dumps({**base, "displayName": "SupportBot v2"}), encoding="utf-8"
    )
    drifted = differ.diff_directories(local, remote)
    assert drifted.has_drift is True
    assert len(drifted.modified) == 1
    fd = drifted.modified[0]
    assert (fd.path, fd.lines_added, fd.lines_removed) == ("app.json", 1, 1)
    assert fd.chars_added > 0
    assert fd.chars_removed > 0
    diff_text = "\n".join(fd.diff_lines)
    assert "--- remote/app.json" in diff_text
    assert "+++ local/app.json" in diff_text
    assert '-  "displayName": "SupportBot",' in diff_text
    assert '+  "displayName": "SupportBot v2",' in diff_text


def test_yaml_canonicalization_and_openapi_readability(tmp_path: Path) -> None:
    """Resource YAML canonicalizes cleanly; OpenAPI preserves readable order."""
    oa_rel = "toolsets/orders/open_api_toolset/open_api_schema.yaml"
    oa_template = (
        "openapi: 3.0.3\ninfo:\n  title: {title}\n  version: {ver}\n"
        "servers:\n  - url: {url}\npaths:\n  /orders:\n"
        "    get:\n      operationId: listOrders\n"
    )
    remote = _write_files(
        tmp_path / "remote",
        {
            "app.yaml": "rootAgent: root\ndisplayName: 'SupportBot'\n",
            "agents/root/root.yaml": "instruction: a.txt\ndisplayName: root\n",
            oa_rel: oa_template.format(
                title="Orders API",
                ver="'1.0'",
                url="'https://api.example.com/v1'",
            ),
        },
    )
    local = _write_files(
        tmp_path / "local",
        {
            "app.yaml": "displayName: SupportBot\nrootAgent: root\n",
            "agents/root/root.yaml": "displayName: root\ninstruction: a.txt\n",
            oa_rel: oa_template.format(
                title='"Orders API"',
                ver='"1.0"',
                url="https://api.example.com/v1",
            ),
        },
    )

    differ = AppDiffer()
    assert differ.diff_directories(local, remote).has_drift is False

    (local / oa_rel).write_text(
        oa_template.format(
            title="Orders API",
            ver="'1.0'",
            url="https://api-v2.example.com/v1",
        ),
        encoding="utf-8",
    )
    drifted = differ.diff_directories(local, remote)
    assert [f.path for f in drifted.modified] == [oa_rel]
    diff_blob = "\n".join(drifted.modified[0].diff_lines)
    assert "api-v2.example.com" in diff_blob
    assert diff_blob.find("servers:") < diff_blob.find("paths:")


def test_uuid_name_stripping_and_non_uuid_detection(tmp_path: Path) -> None:
    """UUID and CES-UUID resource names strip; non-UUID names detect drift."""
    u1, u2 = (
        "11111111-2222-3333-4444-555555555555",
        "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
    )
    c1, c2 = (
        "12345678-1234-1234-1234-1234567890ab",
        "abcdef12-5678-5678-5678-1234567890cd",
    )
    assert UUID_RE.match(u1)
    assert CES_UUID_RESOURCE_RE.match(f"projects/p1/locations/us/apps/{u1}")
    assert CES_UUID_RESOURCE_RE.match(
        f"projects/p1/locations/us/apps/custom-app/agents/{c1}"
    )

    def _app(root: Path, proj: str, uid: str, cid: str) -> Path:
        return _write_files(
            root,
            {
                "app.json": _j(
                    {
                        "name": f"projects/{proj}/locations/us/apps/{uid}",
                        "displayName": "SupportBot",
                    }
                ),
                "agents/root/root.json": _j(
                    {
                        "name": (
                            f"projects/{proj}/locations/us/apps/my-app/"
                            f"agents/{cid}"
                        ),
                        "displayName": "root",
                    }
                ),
                "tools/lookup/lookup.json": _j(
                    {"name": uid, "displayName": "lookup"}
                ),
                "guardrails/safe/safe.json": _j(
                    {"name": uid, "displayName": "safe"}
                ),
            },
        )

    remote = _app(tmp_path / "remote", "proj-prod", u1, c1)
    local = _app(tmp_path / "local", "proj-dev", u2, c2)
    differ = AppDiffer()
    assert differ.diff_directories(local, remote).has_drift is False

    (local / "tools/lookup/lookup.json").write_text(
        _j({"name": "lookup_v2", "displayName": "lookup"}), encoding="utf-8"
    )
    (remote / "tools/lookup/lookup.json").write_text(
        _j({"name": "lookup_v1", "displayName": "lookup"}), encoding="utf-8"
    )
    drifted = differ.diff_directories(local, remote)
    assert [f.path for f in drifted.modified] == ["tools/lookup/lookup.json"]


@pytest.mark.parametrize("fmt", ["json", "yaml"])
def test_null_default_stripping_vs_real_default_change(
    tmp_path: Path, fmt: str
) -> None:
    """Strips schema.default=None in app.{json,yaml}, preserves real values."""
    filename = f"app.{fmt}"

    def _dump(tier_schema: dict[str, Any]) -> str:
        data = {
            "displayName": "SupportBot",
            "variableDeclarations": [
                {"name": "customer_tier", "schema": tier_schema},
                {
                    "name": "retry_count",
                    "schema": {"type": "INTEGER", "default": 0},
                },
            ],
        }
        return _j(data, indent=2) if fmt == "json" else yaml.safe_dump(data)

    remote = _write_files(
        tmp_path / f"r_{fmt}",
        {filename: _dump({"type": "STRING", "default": None})},
    )
    local = _write_files(
        tmp_path / f"l_{fmt}", {filename: _dump({"type": "STRING"})}
    )

    differ = AppDiffer()
    assert differ.diff_directories(local, remote).has_drift is False

    for real_default in ("", False, "gold"):
        (local / filename).write_text(
            _dump({"type": "STRING", "default": real_default}), encoding="utf-8"
        )
        assert differ.diff_directories(local, remote).has_drift is True, (
            f"Failed to detect default={real_default!r}"
        )


def test_env_var_openapi_toolset_and_tool_parity_and_mismatch(
    tmp_path: Path,
) -> None:
    """OpenAPI toolset & tool $env_var resolve cleanly; URL mismatch caught."""
    url_a, url_b = (
        "https://api-dev.example.com/v1",
        "https://api-prod.example.com/v1",
    )
    oa_ts = "toolsets/orders_ts/open_api_toolset/open_api_schema.yaml"
    oa_tool = "tools/billing_tool/open_api_tool/open_api_schema.yaml"
    schema = (
        "openapi: 3.0.3\ninfo:\n  title: API\n  version: '1.0'\n"
        "servers:\n  - url: $env_var\npaths: {}\n"
    )

    def _env(url: str) -> str:
        return _j(
            {
                "toolsets": {"orders_ts": {"openApiToolset": {"url": url}}},
                "tools": {"billing_tool": {"openApiTool": {"url": url}}},
            }
        )

    def _build(root: Path, url: str) -> Path:
        return _write_files(
            root,
            {
                "app.json": _j({"displayName": "SupportBot"}),
                "toolsets/orders_ts/orders_ts.json": _j(
                    {
                        "displayName": "orders_ts",
                        "openApiToolset": {"openApiSchema": oa_ts},
                    }
                ),
                oa_ts: schema,
                "tools/billing_tool/billing_tool.json": _j(
                    {
                        "displayName": "billing_tool",
                        "openApiTool": {
                            "name": "billing_tool",
                            "openApiSchema": oa_tool,
                        },
                    }
                ),
                oa_tool: schema,
                "environment.json": _env(url),
            },
        )

    local_src = _build(tmp_path / "local_src", url_a)
    remote_src = _build(tmp_path / "remote_src", url_a)
    differ = AppDiffer()
    assert differ.diff_app(local_src, remote_dir=remote_src).has_drift is False

    env_b = tmp_path / "prod.env.json"
    env_b.write_text(_env(url_b), encoding="utf-8")
    diff = differ.diff_app(local_src, remote_dir=remote_src, env_file=env_b)
    assert diff.has_drift is True
    assert diff.env_file_applied is True
    assert {"environment.json", oa_ts, oa_tool} <= {
        f.path for f in diff.modified
    }
    assert "$env_var" in (local_src / oa_ts).read_text(encoding="utf-8")
    assert "$env_var" in (remote_src / oa_ts).read_text(encoding="utf-8")


def test_env_var_app_variables_and_two_level_booleans_pre_partition_omission(
    tmp_path: Path,
) -> None:
    """Client-side-only environment.json is omitted pre-partition when empty."""

    def _files(
        env_default: Any, bq_enabled: Any, ignore_unk: Any
    ) -> dict[str, str]:
        return {
            "app.json": _j(
                {
                    "displayName": "SupportBot",
                    "variableDeclarations": [
                        {
                            "name": "env_name",
                            "schema": {
                                "type": "STRING",
                                "default": env_default,
                            },
                        }
                    ],
                    "loggingSettings": {
                        "bigqueryExportSettings": {"enabled": bq_enabled}
                    },
                }
            ),
            "tools/orders_api/orders_api.json": _j(
                {
                    "displayName": "orders_api",
                    "openApiTool": {
                        "name": "orders_api",
                        "ignoreUnknownFields": ignore_unk,
                    },
                }
            ),
        }

    def _env_payload(env_default: str) -> str:
        return _j(
            {
                "app": {
                    "variableDeclarations": [
                        {
                            "name": "env_name",
                            "schema": {
                                "type": "STRING",
                                "default": env_default,
                            },
                        }
                    ],
                    "loggingSettings": {
                        "bigqueryExportSettings": {"enabled": True}
                    },
                },
                "tools": {
                    "orders_api": {"openApiTool": {"ignoreUnknownFields": True}}
                },
            }
        )

    local_src = _write_files(
        tmp_path / "local_src", _files("$env_var", "$env_var", "$env_var")
    )
    remote_src = _write_files(
        tmp_path / "remote_src", _files("staging", True, True)
    )
    env_match = tmp_path / "match.env.json"
    env_match.write_text(_env_payload("staging"), encoding="utf-8")

    differ = AppDiffer()
    ok = differ.diff_app(local_src, remote_dir=remote_src, env_file=env_match)
    assert ok.has_drift is False
    assert ok.only_in_local == []

    env_mismatch = tmp_path / "mismatch.env.json"
    env_mismatch.write_text(_env_payload("prod"), encoding="utf-8")
    diff = differ.diff_app(
        local_src, remote_dir=remote_src, env_file=env_mismatch
    )
    assert diff.has_drift is True
    assert diff.only_in_local == []
    assert [f.path for f in diff.modified] == ["app.json"]


def test_missing_env_file_and_unresolved_env_var_raise_diff_error(
    tmp_path: Path,
) -> None:
    """Missing --env-file and unresolved local $env_var fail fast."""
    local_src = _write_files(
        tmp_path / "local_src",
        {
            "app.json": _j(
                {
                    "displayName": "SupportBot",
                    "variableDeclarations": [
                        {
                            "name": "api_region",
                            "schema": {"type": "STRING", "default": "$env_var"},
                        }
                    ],
                }
            )
        },
    )
    with pytest.raises(DiffError, match="Environment file not found"):
        stage_local_app(
            local_src, tmp_path / "s1", env_file=tmp_path / "nope.json"
        )
    with pytest.raises(DiffError, match=r"\$env_var"):
        stage_local_app(local_src, tmp_path / "s2")


def test_evals_modes_auto_include_ignore(tmp_path: Path) -> None:
    """--evals auto skips remote-only evals, diffs when local tracks evals."""
    local = _make_minimal_json_app(tmp_path / "local")
    remote = _make_minimal_json_app(
        tmp_path / "remote",
        extra_files={
            "evaluations/smoke/smoke.json": '{"displayName": "smoke"}\n',
            "evaluationDatasets/ds1/ds1.json": '{"displayName": "ds1"}\n',
            "evaluationExpectations/ex1/ex1.json": '{"displayName": "ex1"}\n',
        },
    )

    auto_rep = AppDiffer(evals_mode="auto").diff_directories(local, remote)
    assert auto_rep.has_drift is False
    assert len(auto_rep.skipped_eval_files) == 3

    inc_rep = AppDiffer(evals_mode="include").diff_directories(local, remote)
    assert inc_rep.has_drift is True
    assert len(inc_rep.only_in_remote) == 3
    assert inc_rep.skipped_eval_files == []

    ign_rep = AppDiffer(evals_mode="ignore").diff_directories(local, remote)
    assert ign_rep.has_drift is False
    assert len(ign_rep.skipped_eval_files) == 3

    _write_files(local, {"evaluations/loc/loc.json": '{"displayName": "l"}\n'})
    auto_loc = AppDiffer(evals_mode="auto").diff_directories(local, remote)
    assert auto_loc.has_drift is True
    assert auto_loc.skipped_eval_files == []
    assert [f.path for f in auto_loc.only_in_local] == [
        "evaluations/loc/loc.json"
    ]

    ign_loc = AppDiffer(evals_mode="ignore").diff_directories(local, remote)
    assert ign_loc.has_drift is False
    assert len(ign_loc.skipped_eval_files) == 4

    with pytest.raises(DiffError):
        AppDiffer(evals_mode="invalid_mode").diff_directories(local, remote)


def test_valid_roots_scoping_and_exclude_globs(tmp_path: Path) -> None:
    """Non-CES repo files are ignored; valid roots, dynamic remote roots, and globs work."""
    local = _make_minimal_json_app(
        tmp_path / "local",
        extra_files={
            "README.md": "# Internal docs\n",
            "deploy/release.py": "print('deploy')\n",
            ".github/workflows/ci.yml": "name: ci\n",
            "tests/test_bot.py": "def test_ok(): pass\n",
            "pythonEnvFiles/requirements.txt": "requests==2.32.0\n",
            "examples/demo/demo.json": '{"displayName": "demo"}\n',
            "futureCesDir/item.json": '{"v": 2}\n',
        },
    )
    remote = _make_minimal_json_app(
        tmp_path / "remote",
        extra_files={
            "pythonEnvFiles/requirements.txt": "requests==2.32.0\n",
            "examples/demo/demo.json": '{"displayName": "demo_old"}\n',
            "futureCesDir/item.json": '{"v": 1}\n',
        },
    )

    rep = AppDiffer().diff_directories(local, remote)
    assert rep.only_in_local == []
    assert {f.path for f in rep.modified} == {
        "examples/demo/demo.json",
        "futureCesDir/item.json",
    }

    rep_ex = AppDiffer(
        exclude_patterns=("examples/", "futureCesDir/*", "*.txt")
    ).diff_directories(local, remote)
    assert rep_ex.has_drift is False


def test_python_ast_symbol_extraction() -> None:
    """Extracts funcs, async funcs, methods, decorated funcs, classes, consts, <module>."""
    remote_code = """\
import os

TIMEOUT = 10
MAX_RETRIES: int = 3

def old_helper() -> int:
    return 1

@staticmethod
def decorated_fn(x: int) -> int:
    return x + 1

async def fetch_order(order_id: str) -> dict:
    return {'id': order_id}

class OrderClient:
    BASE = 'https://a.example.com'

    def get(self, oid: str) -> str:
        return oid

    async def aget(self, oid: str) -> str:
        return oid
"""
    local_code = """\
import os
import sys

TIMEOUT = 30
MAX_RETRIES: int = 5

def new_helper() -> int:
    return 2

@classmethod
def decorated_fn(x: int) -> int:
    return x + 1

async def fetch_order(order_id: str) -> dict:
    return {'id': order_id, 'ok': True}

class OrderClient:
    BASE = 'https://b.example.com'

    def get(self, oid: str) -> str:
        return f'order:{oid}'

    async def aget(self, oid: str) -> str:
        return oid
"""
    by_name = {
        s.name: (s.kind, s.status)
        for s in diff_python_symbols(remote_code, local_code)
    }
    assert by_name == {
        "TIMEOUT": ("const", "modified"),
        "MAX_RETRIES": ("const", "modified"),
        "new_helper()": ("func", "added"),
        "old_helper()": ("func", "removed"),
        "decorated_fn()": ("func", "modified"),
        "fetch_order()": ("func", "modified"),
        "class OrderClient": ("class", "modified"),
        "OrderClient.get()": ("method", "modified"),
        "<module>": ("module", "modified"),
    }


def test_python_ast_syntax_error_fallback() -> None:
    """SyntaxError in Python source falls back cleanly to empty symbol list."""
    assert diff_python_symbols("def ok(): pass\n", "def broken(:\n") == []
    assert diff_python_symbols("def broken(:\n", "def ok(): pass\n") == []


def test_json_and_yaml_symbol_extraction() -> None:
    """Extracts app variableDeclarations (incl. None vs list) & nested dict keys."""
    v = lambda name, typ, default: {  # noqa: E731
        "name": name,
        "schema": {"type": typ, "default": default},
    }
    r_app = _j({"displayName": "SupportBot"})
    l_app = _j(
        {
            "displayName": "SupportBot",
            "variableDeclarations": [v("region", "STRING", "us")],
        }
    )
    assert [
        (s.name, s.kind, s.status)
        for s in diff_file_symbols("app.json", r_app, l_app)
    ] == [("variable:region", "variable", "added")]
    assert [
        (s.name, s.kind, s.status)
        for s in diff_file_symbols("app.json", l_app, r_app)
    ] == [("variable:region", "variable", "removed")]

    r_yaml = yaml.safe_dump(
        {
            "variableDeclarations": [
                v("tier", "STRING", "free"),
                v("legacy", "BOOLEAN", False),
            ]
        }
    )
    l_yaml = yaml.safe_dump(
        {
            "variableDeclarations": [
                v("tier", "STRING", "pro"),
                v("region", "STRING", "eu"),
            ]
        }
    )
    assert {
        s.name: (s.kind, s.status)
        for s in diff_file_symbols("app.yaml", r_yaml, l_yaml)
    } == {
        "variable:tier": ("variable", "modified"),
        "variable:region": ("variable", "added"),
        "variable:legacy": ("variable", "removed"),
    }

    env_r = _j(
        {
            "toolsets": {
                "orders_ts": {
                    "openApiToolset": {"url": "https://a.example.com"}
                },
                "old_ts": {
                    "openApiToolset": {"url": "https://old.example.com"}
                },
            }
        }
    )
    env_l = _j(
        {
            "toolsets": {
                "orders_ts": {
                    "openApiToolset": {"url": "https://b.example.com"}
                }
            }
        }
    )
    assert {
        s.name: (s.kind, s.status)
        for s in diff_file_symbols("environment.json", env_r, env_l)
    } == {
        "toolsets.orders_ts": ("key", "modified"),
        "toolsets.old_ts": ("key", "removed"),
    }

    tool_syms = diff_file_symbols(
        "tools/lookup/lookup.json",
        _j({"pythonFunction": {"name": "lookup", "description": "Old"}}),
        _j({"pythonFunction": {"name": "lookup", "description": "New"}}),
    )
    assert [(s.name, s.kind, s.status) for s in tool_syms] == [
        ("pythonFunction.description", "key", "modified")
    ]
    assert diff_file_symbols("global_instruction.txt", "a", "b") == []
    assert diff_file_symbols("app.json", "{bad", "{}") == []


def test_git_working_tree_source_label_and_manifest_rel(
    tmp_path: Path,
) -> None:
    """Working tree in a git repo reports branch/SHA/dirty and repo-relative manifest."""
    repo = tmp_path / "repo"
    app_sub = _make_minimal_json_app(repo / "apps" / "SupportBot")
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "tester@example.com")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "v1 baseline")

    clean_desc = describe_local_source(app_sub)
    assert "main" in clean_desc
    assert "[dirty]" not in clean_desc

    (app_sub / "global_instruction.txt").write_text(
        "Dirty.\n", encoding="utf-8"
    )
    wt_desc = describe_local_source(app_sub)
    assert "main" in wt_desc
    assert "[dirty]" in wt_desc

    remote_v1 = _make_minimal_json_app(tmp_path / "remote_v1")
    rep = AppDiffer().diff_app(app_sub, remote_dir=remote_v1)
    assert rep.has_drift is True
    assert rep.app_manifest_rel == "apps/SupportBot/app.json"


def test_binary_empty_crlf_and_eof_edge_cases(tmp_path: Path) -> None:
    """Handles binary files, empty files, CRLF/CR, and missing EOF newline."""
    remote = _write_files(
        tmp_path / "remote",
        {
            "app.json": '{"displayName": "SupportBot"}\n',
            "global_instruction.txt": b"Line 1\r\nLine 2",
            "pythonEnvFiles/empty.txt": b"",
            "pythonEnvFiles/same.bin": b"\x00\x01\x02\xff",
            "pythonEnvFiles/diff.bin": b"\x00\x01\x02",
            "pythonEnvFiles/bad_utf8.dat": b"\x80\x81\x82",
        },
    )
    local = _write_files(
        tmp_path / "local",
        {
            "app.json": '{"displayName": "SupportBot"}',
            "global_instruction.txt": b"Line 1\nLine 2\n",
            "pythonEnvFiles/empty.txt": b"",
            "pythonEnvFiles/same.bin": b"\x00\x01\x02\xff",
            "pythonEnvFiles/diff.bin": b"\x00\x01\x03",
            "pythonEnvFiles/bad_utf8.dat": b"\x80\x81\x83",
        },
    )

    rep = AppDiffer().diff_directories(local, remote)
    mod = {f.path: f for f in rep.modified}
    assert set(mod) == {
        "pythonEnvFiles/diff.bin",
        "pythonEnvFiles/bad_utf8.dat",
    }
    for rel, fd in mod.items():
        assert fd.binary is True
        assert fd.symbols == []
        assert (
            fd.lines_added,
            fd.lines_removed,
            fd.chars_added,
            fd.chars_removed,
        ) == (0, 0, 0, 0)
        assert (
            f"Binary files remote/{rel} and local/{rel} differ" in fd.diff_lines
        )


def test_zip_slip_and_symlink_protection_in_export_remote_app(
    tmp_path: Path,
) -> None:
    """export_remote_app rejects path traversal, symlinks, and empty payloads."""
    app_id = "projects/p/locations/us/apps/a"

    evil_zip = _make_zip_bytes({"app.json": "{}", "../evil.txt": "pwned"})
    with pytest.raises(DiffError):
        export_remote_app(_mock_export_apps(evil_zip), app_id, tmp_path / "d1")
    assert not (tmp_path / "evil.txt").exists()

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("app.json", "{}")
        info = zipfile.ZipInfo("link.txt")
        info.external_attr = 0o120777 << 16
        zf.writestr(info, "/etc/passwd")
    with pytest.raises(DiffError):
        export_remote_app(
            _mock_export_apps(buf.getvalue()), app_id, tmp_path / "d2"
        )

    with pytest.raises(DiffError):
        export_remote_app(_mock_export_apps(b""), app_id, tmp_path / "d3")


def test_remote_dir_wrapper_discovery_and_mutual_exclusion(
    tmp_path: Path,
) -> None:
    """--remote-dir discovers wrapper app dir and enforces mutual exclusion."""
    local = _make_minimal_json_app(tmp_path / "local_app")
    remote_wrapper = tmp_path / "pulled_wrapper"
    _make_minimal_json_app(remote_wrapper / "SupportBot")

    differ = AppDiffer()
    report = differ.diff_app(local, remote_dir=remote_wrapper)
    assert report.has_drift is False
    assert report.remote_display_name == "SupportBot"
    assert report.remote_app is not None

    with pytest.raises(DiffError):
        differ.diff_app(
            local,
            remote_dir=remote_wrapper,
            app_name="projects/p/locations/us/apps/a",
        )
    with pytest.raises(DiffError):
        differ.diff_app(local, remote_dir=remote_wrapper, version_id="v1")


def test_only_in_local_and_only_in_remote_deltas(tmp_path: Path) -> None:
    """Separates only_in_local vs only_in_remote with exact line/char counts."""
    local = _make_minimal_json_app(
        tmp_path / "local",
        extra_files={
            "tools/new_tool/new_tool.json": '{"displayName": "new"}\n'
        },
    )
    remote = _make_minimal_json_app(
        tmp_path / "remote",
        extra_files={
            "guardrails/old_guard/old_guard.json": '{"displayName": "old"}\n'
        },
    )

    rep = AppDiffer().diff_directories(local, remote)
    assert [f.path for f in rep.only_in_local] == [
        "tools/new_tool/new_tool.json"
    ]
    assert [f.path for f in rep.only_in_remote] == [
        "guardrails/old_guard/old_guard.json"
    ]
    assert rep.only_in_local[0].lines_added > 0
    assert rep.only_in_local[0].chars_added > 0
    assert rep.only_in_local[0].diff_lines == []
    assert rep.only_in_remote[0].lines_removed > 0
    assert rep.only_in_remote[0].chars_removed > 0
    assert rep.only_in_remote[0].diff_lines == []


def test_openapi_yaml_mixed_int_and_str_response_keys_no_crash(
    tmp_path: Path,
) -> None:
    """OpenAPI 3.0 YAML with int (200) + str ('default') keys does not crash."""
    base_oa = (
        "openapi: 3.0.0\ninfo:\n  title: Pets\n  version: '1.0'\npaths:\n"
        "  /pets:\n    get:\n      responses:\n"
        "        200:\n          description: OK\n"
        "        default:\n          description: Err\n"
    )
    oa_rel = "toolsets/petstore/open_api_schema.yaml"
    remote = _write_files(
        tmp_path / "remote",
        {"app.json": '{"displayName": "D"}\n', oa_rel: base_oa},
    )
    local = _write_files(
        tmp_path / "local",
        {
            "app.json": '{"displayName": "D"}\n',
            oa_rel: base_oa.replace("description: OK", "description: OK v2"),
        },
    )

    report = AppDiffer().diff_directories(local, remote)
    assert [f.path for f in report.modified] == [oa_rel]
    assert any(s.name == "paths./pets" for s in report.modified[0].symbols)


def test_yaml_symbols_mixed_nonstring_top_and_nested_keys() -> None:
    """YAML mappings with mixed int/bool/str keys extract symbols without TypeError."""
    remote = "name: test\n200: ok\non: true\nnested:\n  1: a\n  b: c\n"
    local = "name: test\n200: changed\non: false\nnested:\n  1: a2\n  b: c\n"
    names = {s.name for s in diff_file_symbols("tools/x/x.yaml", remote, local)}
    assert {"200", "True", "nested.1"} <= names


def test_archive_rejects_dot_regular_file_as_diff_error(tmp_path: Path) -> None:
    """Regular ZIP members named '.' or './.' raise DiffError, not IsADirectoryError."""
    for idx, bad_name in enumerate((".", "./.")):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr(zipfile.ZipInfo(bad_name), b"payload")
        with pytest.raises(DiffError):
            export_remote_app(
                _mock_export_apps(buf.getvalue()),
                "projects/p/locations/us/apps/a",
                tmp_path / f"zip_dot_{idx}",
            )


def test_exclude_directory_prefix_without_trailing_slash(
    tmp_path: Path,
) -> None:
    """--exclude dir without trailing slash matches subdir files but not sibling prefix."""
    local = _make_minimal_json_app(
        tmp_path / "local",
        extra_files={
            "agents/experimental/agent.json": '{"displayName": "exp_new"}\n',
            "agents/experimental_v2/agent.json": '{"displayName": "v2_new"}\n',
        },
    )
    remote = _make_minimal_json_app(
        tmp_path / "remote",
        extra_files={
            "agents/experimental/agent.json": '{"displayName": "exp_old"}\n',
            "agents/experimental_v2/agent.json": '{"displayName": "v2_old"}\n',
        },
    )

    rep = AppDiffer(exclude_patterns=("agents/experimental",)).diff_directories(
        local, remote
    )
    assert [f.path for f in rep.modified] == [
        "agents/experimental_v2/agent.json"
    ]


def test_json_yaml_and_openapi_distinguish_bool_from_int(
    tmp_path: Path,
) -> None:
    """bool vs int (1 vs True, 0 vs False) is detected in symbols and OpenAPI equality."""
    assert {
        s.name
        for s in diff_file_symbols(
            "tools/x/x.json",
            '{"flag": 1, "nested": {"v": 0}}',
            '{"flag": true, "nested": {"v": false}}',
        )
    } == {"flag", "nested.v"}
    assert {
        s.name
        for s in diff_file_symbols(
            "tools/x/x.yaml",
            "flag: 1\nnested:\n  v: 0\n",
            "flag: true\nnested:\n  v: false\n",
        )
    } == {"flag", "nested.v"}

    oa_rel = "toolsets/ts/open_api_schema.yaml"
    local = _write_files(
        tmp_path / "local",
        {
            "app.json": '{"displayName": "A"}\n',
            oa_rel: "openapi: 3.0.0\nx-flag: true\nx-zero: false\n",
        },
    )
    remote = _write_files(
        tmp_path / "remote",
        {
            "app.json": '{"displayName": "A"}\n',
            oa_rel: "openapi: 3.0.0\nx-flag: 1\nx-zero: 0\n",
        },
    )
    assert [
        f.path for f in AppDiffer().diff_directories(local, remote).modified
    ] == [oa_rel]


def test_resource_yaml_mixed_type_keys_different_order_no_drift(
    tmp_path: Path,
) -> None:
    """Semantically identical resource YAML with mixed-type keys in different orders yields NO DRIFT."""
    rel = "tools/mixed/mixed.yaml"
    remote = _write_files(
        tmp_path / "remote",
        {
            "app.yaml": "displayName: Demo\n",
            rel: "z: 1\n200: ok\non: true\nnull: nil\nnested:\n  b: two\n  10: ten\n  off: false\n",
        },
    )
    local_yaml = "null: nil\non: true\n200: ok\nz: 1\nnested:\n  off: false\n  10: ten\n  b: two\n"
    local = _write_files(
        tmp_path / "local", {"app.yaml": "displayName: Demo\n", rel: local_yaml}
    )

    differ = AppDiffer()
    assert differ.diff_directories(local, remote).has_drift is False

    (local / rel).write_text(
        local_yaml.replace("200: ok", "200: changed"), encoding="utf-8"
    )
    assert [
        f.path for f in differ.diff_directories(local, remote).modified
    ] == [rel]
