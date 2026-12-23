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

"""Unit tests for ``cxas_scrapi.core.app_tree``."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from cxas_scrapi.core.app_tree import (
    is_openapi_schema_document,
    is_openapi_schema_file,
    resolve_app_root_entry,
    resolve_confined_app_entry,
    resolve_visible_manifest_ref,
)
from tests.cxas_scrapi.app_fixtures import make_app_dir as _make_app

if TYPE_CHECKING:
    import pytest


def test_app_tree_helpers_accept_relative_and_symlinked_app_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_parent = tmp_path / "real"
    app, _ = _make_app(
        real_parent,
        "app",
        files={
            "schemas/api.yaml": "openapi: 3.0.0\n",
            "agents/a1/a1.json": '{"displayName": "a1"}\n',
        },
    )
    link_parent = tmp_path / "link_parent"
    link_parent.symlink_to(real_parent)
    link_entry = app / "schemas/alias.yaml"
    link_entry.symlink_to(app / "schemas/api.yaml")
    expected_schema = app.resolve() / "schemas/api.yaml"
    monkeypatch.chdir(real_parent)
    for app_ref in (link_parent / "app", Path("app")):
        assert (
            resolve_visible_manifest_ref(
                app_ref,
                Path("tools/t/t.json"),
                "schemas/api.yaml",
                "OpenAPI schema",
                required=True,
            )
            == expected_schema
        )
        assert (
            resolve_confined_app_entry(link_entry, app_ref, "test")
            == expected_schema
        )
        assert resolve_app_root_entry(app_ref, "agents") == (
            app.resolve() / "agents",
            app.resolve() / "agents",
        )


def test_is_openapi_schema_document_and_file(tmp_path: Path) -> None:
    assert is_openapi_schema_document({"openapi": "3.0.0", "paths": {}})
    assert is_openapi_schema_document({"swagger": "2.0"})
    for non_schema in (
        {"openapi": "3.0.0", "displayName": "t"},
        {"openapi": "3.0.0", "openApiTool": {}},
        {"openapi": "3.0.0", "openApiToolset": {}},
        ["openapi"],
    ):
        assert not is_openapi_schema_document(non_schema)
    schema_f = tmp_path / "spec.yaml"
    schema_f.write_text("openapi: 3.0.0\npaths: {}\n", encoding="utf-8")
    tool_f = tmp_path / "tool.yaml"
    tool_f.write_text("displayName: api\nopenapi: 3.0.0\n", encoding="utf-8")
    bad_f = tmp_path / "bad.json"
    bad_f.write_text("{not json", encoding="utf-8")
    assert is_openapi_schema_file(schema_f)
    assert not is_openapi_schema_file(tool_f)
    assert not is_openapi_schema_file(bad_f)
    assert not is_openapi_schema_file(tmp_path / "missing.yaml")
