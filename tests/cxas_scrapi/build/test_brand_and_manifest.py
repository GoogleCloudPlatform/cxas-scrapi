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

"""Tests for cross-profile leak scanning, manifest provenance, and root_agent."""

from __future__ import annotations

import hashlib
import os
import subprocess
import zipfile
from typing import TYPE_CHECKING

import pytest

from cxas_scrapi.build.builder import BuildError, build_all
from cxas_scrapi.build.manifests import ManifestError
from cxas_scrapi.core.contracts import (
    BUILD_MANIFEST_FILENAME,
    BuildManifest,
    ProvenanceKind,
)
from tests.cxas_scrapi.build_fixtures import make_build_workspace

if TYPE_CHECKING:
    from pathlib import Path

_BLOCKS_KEY = "manifests/locales/content_blocks.yaml"
_GIT_ENV = {
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
}


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
        env={**os.environ, **_GIT_ENV},
    )
    return proc.stdout.strip()


def _load_manifest(out_dir: Path) -> BuildManifest:
    return BuildManifest.load_json(out_dir / BUILD_MANIFEST_FILENAME)


_P2 = "Profile Two"
_LK = "tools/lookup/lookup.json"
_APP = {"displayName": "@@profile.display_name@@", "rootAgent": "default_agent"}
_P2R = {"display_name": "Rival Brand", "legal_entity": "Rival LLC"}
_P2M = {"display_name": "Müller Bank"}
_LEAK_CASES = [
    ({}, "agents/greeting/instruction.txt", "Contact Profile Two.\n", _P2),
    ({}, _LK, {"displayName": "lookup", "description": "Profile Two API"}, _P2),
    (
        {},
        _LK,
        '{"displayName":"lookup","description":"Profile\\u0020Two"}',
        _P2,
    ),
    ({}, "tools/lookup/schema.yaml", "info:\n  title: Profile Two\n", _P2),
    (_P2R, "app.json", {**_APP, "description": "By Rival LLC"}, "Rival LLC"),
    (_P2M, "app.json", {**_APP, "description": "Müller Bank"}, "Müller Bank"),
]


@pytest.mark.parametrize(("p2_patch", "rel", "body", "leaked"), _LEAK_CASES)
def test_cross_profile_identity_leak_detected_across_all_outputs(
    tmp_path: Path,
    p2_patch: dict[str, str],
    rel: str,
    body: str | dict[str, str],
    leaked: str,
) -> None:
    ws = make_build_workspace(tmp_path)
    if p2_patch:
        ws.edit_m(
            "profiles/profile_2/identity.yaml", lambda d: d.update(p2_patch)
        )
    ws.w(rel, body)
    msg = rf"{rel}: leaked identity value '{leaked}' from profile 'profile_2'"
    with pytest.raises(BuildError, match=msg):
        ws.build("out_leak", profile="profile_1")


def test_cross_profile_leak_scan_allows_prefix_brands_and_skips_binaries(
    tmp_path: Path,
) -> None:
    ws = make_build_workspace(tmp_path)
    p1 = {
        "display_name": "Acme Plus",
        "legal_entity": "Acme Corp UK",
        "urls": {"support": "https://acme.example.com/uk"},
    }
    p2 = {
        "display_name": "Acme",
        "legal_entity": "Acme Corp",
        "urls": {"support": "https://acme.example.com"},
    }
    ws.edit_m("profiles/profile_1/identity.yaml", lambda d: d.update(p1))
    ws.edit_m("profiles/profile_2/identity.yaml", lambda d: d.update(p2))
    ws.w("agents/greeting/instruction.txt", "Welcome to Acme Plus.\n")
    ws.w("agents/greeting/logo.bin", b"\x89PNG\r\n\x1a\n\xff\xfe\x80")
    ws.w(_LK, {"url": "https://acme.example.com/uk"})
    assert ws.build("out_prefix", profile="profile_1").out_dir.is_dir()


def test_cross_profile_leak_scan_skips_unshipped_notes_but_scans_referenced_schema(
    tmp_path: Path,
) -> None:
    ws = make_build_workspace(tmp_path)
    ws.w("notes/README.md", "Compare Profile One vs Profile Two.\n")
    assert ws.build("out_notes", profile="profile_1").out_dir.is_dir()
    oa = {"name": "ext", "openApiSchema": "../../schemas/api.yaml"}
    ws.w("tools/ext/ext.json", {"displayName": "ext", "openApiTool": oa})
    ws.w("schemas/api.yaml", "openapi: 3.0.3\ninfo:\n  title: Profile Two\n")
    msg = r"schemas/api\.yaml: leaked identity value 'Profile Two' from profile 'profile_2'"
    with pytest.raises(BuildError, match=msg):
        ws.build("out_ref_leak", profile="profile_1")


def test_build_manifest_hashes_content_blocks_at_locales_path(
    tmp_path: Path,
) -> None:
    ws = make_build_workspace(tmp_path)
    bf = ws.manifests / "locales/content_blocks.yaml"
    sha = hashlib.sha256(bf.read_bytes()).hexdigest()
    assert (
        _load_manifest(ws.build("out_blocks").out_dir).inputs[_BLOCKS_KEY]
        == sha
    )
    bf.unlink()
    assert (
        _BLOCKS_KEY not in _load_manifest(ws.build("out_none").out_dir).inputs
    )


def test_build_manifest_git_dirty_ignores_unignored_output_and_staging_dirs(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    ws = make_build_workspace(repo)
    ws.edit_m(
        "profiles/profile_1/channel_policy.yaml",
        lambda d: d["channels"].pop("VOICE_TELEPHONY", None),
    )
    for cmd in (("init",), ("add", "."), ("commit", "-m", "initial")):
        _git(repo, *cmd)
    head_sha = _git(repo, "rev-parse", "HEAD")
    out_dir = repo / "dist/profile_1/digital_app"
    m1 = _load_manifest(ws.build(out_dir).out_dir)
    assert (m1.source.git_sha, m1.source.dirty) == (head_sha, False)
    assert _load_manifest(ws.build(out_dir).out_dir).source.dirty is False
    reps = build_all(ws.core, ws.manifests, repo / "dist_all", "prod")
    assert all(_load_manifest(r.out_dir).source.dirty is False for r in reps)
    ws.w("global_instruction.txt", "Modified @@profile.display_name@@\n")
    m_d = _load_manifest(ws.build(out_dir).out_dir)
    assert (m_d.source.git_sha, m_d.source.dirty) == (head_sha, True)


@pytest.mark.parametrize(
    ("source", "owner"),
    [("core", r"core/app\.json"), ("env", r"envs/prod\.yaml")],
)
def test_snake_case_root_agent_rejected_with_camel_case_hint(
    tmp_path: Path, source: str, owner: str
) -> None:
    ws = make_build_workspace(tmp_path)
    ws.edit_m(
        "profiles/profile_1/channel_policy.yaml",
        lambda d: d["channels"]["DIGITAL_APP"].__setitem__(
            "entry_agent", "default_agent"
        ),
    )
    if source == "core":
        ws.w("app.json", {"displayName": "App", "root_agent": "default_agent"})
    else:
        ws.env_prod(app={"root_agent": "default_agent"})
    with pytest.raises(BuildError, match=rf"{owner}.*root_agent.*rootAgent"):
        ws.build("out_snake")


def test_cross_profile_leak_scan_detects_foreign_identity_in_yaml_comments(
    tmp_path: Path,
) -> None:
    ws = make_build_workspace(tmp_path)
    ws.w(
        "tools/lookup/schema.yaml",
        '# Internal spec for Profile Two only\nopenapi: "3.0.3"\n'
        'info:\n  title: "Shared API"\npaths: {}\n',
    )
    with pytest.raises(
        BuildError,
        match=r"tools/lookup/schema\.yaml: leaked identity value 'Profile Two' from profile 'profile_2'",
    ):
        ws.build("out_yaml_comment_leak", profile="profile_1")


def test_whitespace_only_channel_entry_agent_is_rejected(
    tmp_path: Path,
) -> None:
    ws = make_build_workspace(tmp_path)
    ws.edit_m(
        "profiles/profile_1/channel_policy.yaml",
        lambda d: d["channels"]["VOICE_TELEPHONY"].__setitem__(
            "entry_agent", "   "
        ),
    )
    with pytest.raises((ManifestError, BuildError)):
        ws.build("out_blank_entry_agent", ch="VOICE_TELEPHONY")


def test_build_manifest_tracks_rendered_github_workflow_outputs_and_provenance(
    tmp_path: Path,
) -> None:
    ws = make_build_workspace(tmp_path)
    rel = ".github/workflows/deploy.yml"
    ws.w(rel, 'name: "Deploy @@profile.display_name@@"\n')
    rep = ws.build("out_workflow", zip_=True)
    rendered_bytes = (rep.out_dir / rel).read_bytes()
    assert b"Deploy Profile One" in rendered_bytes
    assert rep.zip_path is not None
    with zipfile.ZipFile(rep.zip_path) as zf:
        assert f"agent/{rel}" in zf.namelist()
    bm = _load_manifest(rep.out_dir)
    assert bm.outputs[rel] == hashlib.sha256(rendered_bytes).hexdigest()
    assert ProvenanceKind.TOKEN in {e.kind for e in bm.provenance[rel]}
