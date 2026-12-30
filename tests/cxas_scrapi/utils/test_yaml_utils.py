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

"""Unit tests for ``cxas_scrapi.utils.yaml_utils``."""

from __future__ import annotations

import errno
import os
from pathlib import Path

import pytest
import yaml
from google.cloud.ces_v1beta import types as ces_types

from cxas_scrapi.utils.yaml_utils import (
    TOOL_NAME_CONTAINERS,
    TOOLSET_NAME_CONTAINERS,
    ConfinedPathError,
    UniqueKeyYaml12SafeLoader,
    is_escaping_path_ref,
    load_yaml_12,
    parse_openapi_schema_file_ref,
    resolve_confined_path,
)


def test_unique_key_yaml12_loader_booleans_duplicates_and_merges() -> None:
    parsed = yaml.load(
        "country: NO\non: ON\noff: OFF\nyes: yes\nt: true\nf: FALSE\n",
        Loader=UniqueKeyYaml12SafeLoader,
    )
    assert parsed == {
        "country": "NO",
        "on": "ON",
        "off": "OFF",
        "yes": "yes",
        "t": True,
        "f": False,
    }
    for dup_doc in (
        "a: 1\na: 2\n",
        "base: &b\n  k: 1\n  k: 2\nchild:\n  <<: *b\n",
    ):
        with pytest.raises(
            yaml.constructor.ConstructorError, match="Duplicate"
        ):
            load_yaml_12(dup_doc, unique_keys=True)
    merged = load_yaml_12(
        "base: &b\n  k: 1\n  country: NO\nchild:\n  <<: *b\n  k: 2\n",
        unique_keys=True,
    )
    assert merged["child"] == {"k": 2, "country": "NO"}


@pytest.mark.parametrize("unique_keys", [False, True])
def test_load_yaml_12_explicit_map_tag_on_sequence_raises_constructor_error(
    unique_keys: bool,
) -> None:
    with pytest.raises(yaml.constructor.ConstructorError):
        load_yaml_12("!!map [a]", unique_keys=unique_keys)


def test_is_escaping_path_ref_and_parse_openapi_schema_ref() -> None:
    for bad in (
        "C:/outside/schema.yaml",
        r"D:\outside\schema.yaml",
        "C:outside/schema.yaml",
        "c:../outside/schema.yaml",
        "file:///etc/passwd",
        "/abs/path.yaml",
    ):
        assert is_escaping_path_ref(bad)
        assert parse_openapi_schema_file_ref(bad) == bad
    assert not is_escaping_path_ref("schemas/api:v1.yaml")
    assert parse_openapi_schema_file_ref("schemas/api:v1.yaml") == (
        "schemas/api:v1.yaml"
    )
    assert parse_openapi_schema_file_ref("https://example.com/a.yaml") is None
    assert parse_openapi_schema_file_ref("data:text/yaml,openapi:3") is None


def test_tool_and_toolset_containers_cover_proto_oneofs() -> None:
    proto_keys = {
        name
        for desc in (
            ces_types.Tool.pb().DESCRIPTOR,
            ces_types.Toolset.pb().DESCRIPTOR,
        )
        for oneof in desc.oneofs
        for proto_field in oneof.fields
        for name in (proto_field.name, proto_field.camelcase_name)
    }
    declared = set(TOOL_NAME_CONTAINERS) | set(TOOLSET_NAME_CONTAINERS)
    assert proto_keys <= declared


def test_resolve_confined_path_accepts_normal_subpath(tmp_path: Path) -> None:
    sub = tmp_path / "content" / "python_lib"
    sub.mkdir(parents=True)
    target = sub / "mod.py"
    target.write_text("X = 1\n", encoding="utf-8")

    assert (
        resolve_confined_path(
            tmp_path, "content/python_lib/mod.py", label="test"
        )
        == target.resolve()
    )


@pytest.mark.parametrize(
    "bad_rel",
    [
        "",
        "/etc/passwd",
        "../outside.py",
        "a/../../outside.py",
        "bad\x00path.py",
        "C:drive.py",
        "file:///etc/passwd",
    ],
)
def test_resolve_confined_path_rejects_unsafe_paths(
    tmp_path: Path, bad_rel: str
) -> None:
    with pytest.raises(ValueError, match="escapes app directory"):
        resolve_confined_path(tmp_path, bad_rel, label="manifest")


def test_resolve_confined_path_rejects_symlinks_and_oserror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = tmp_path / "outside.py"
    outside.write_text("SECRET = 1\n", encoding="utf-8")
    root = tmp_path / "app"
    root.mkdir()
    os.symlink(outside, root / "link.py")

    with pytest.raises(ValueError, match="escapes app directory"):
        resolve_confined_path(root, "link.py", label="manifest")

    def _boom(self: Path) -> Path:
        raise OSError("path resolution failed")

    monkeypatch.setattr(Path, "resolve", _boom)
    with pytest.raises(ValueError, match="could not be resolved"):
        resolve_confined_path(root, "normal.py", label="manifest")


def test_resolve_confined_path_rejects_root_symlink_loop_and_long_segment(
    tmp_path: Path,
) -> None:
    loop_a = tmp_path / "loop_a"
    loop_b = tmp_path / "loop_b"
    os.symlink(loop_b, loop_a)
    os.symlink(loop_a, loop_b)
    with pytest.raises(ValueError, match=r"could not be resolved|symlink|loop"):
        resolve_confined_path(loop_a, "normal.py", label="manifest")

    root = tmp_path / "app"
    root.mkdir()
    with pytest.raises(ValueError, match=r"could not be resolved|escapes"):
        resolve_confined_path(root, "a" * 300, label="manifest")


def test_resolve_confined_path_reports_errno_for_long_segment(
    tmp_path: Path,
) -> None:
    root = tmp_path / "app"
    root.mkdir()
    with pytest.raises(ConfinedPathError) as info:
        resolve_confined_path(root, "a" * 300, label="manifest")
    assert info.value.errno == errno.ENAMETOOLONG
    with pytest.raises(ConfinedPathError) as info:
        resolve_confined_path(root, "../x.py", label="manifest")
    assert info.value.errno is None
